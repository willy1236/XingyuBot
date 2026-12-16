"""T-02～T-04 驗收測試共用：在同一個 pytest process 內，以「少了某些憑證的資料庫」重新初始化 runtime。

驗收條件都是「測試資料庫刪掉某個憑證後啟動」。開子 process 每次要 5 秒以上，所以改成：
範本資料庫建一次，每個案例複製一份、刪掉憑證，`_reset()` 後以它重新初始化；案例結束再還原成 pytest session 的資料庫。
只有啟動時的 log 與 exit code 才需要子 process（見 `test_feature_gating.py` 的啟動 log）。
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from sqlmodel import Session, select

from starlib import runtime, sqldb
from starlib.database import (
    AccessToken,
    APIType,
    Credential,
    CredentialType,
    IdentifierSecret,
    OAuthClient,
    WebSubConfig,
)
from tests.helpers import temp_db
from tests.runtime import harness as h

TOKEN_MODELS = (AccessToken, IdentifierSecret, OAuthClient, WebSubConfig)

#: 資料庫沒有 seed 的外部服務憑證；範本補上，才能驗「有設定的照常運作」
_EXTRA = [
    (APIType.Osu, 1, CredentialType.Id_Secret),
    (APIType.Steam, 1, CredentialType.Bearer_Token),
    (APIType.ZeroTier, 1, CredentialType.Bearer_Token),
    (APIType.NetBird, 1, CredentialType.Bearer_Token),
]


@dataclass(frozen=True)
class Missing:
    """整組憑證不存在。"""

    api_type: APIType
    seq: int = 1


@dataclass(frozen=True)
class Blank:
    """憑證資料列存在，但某個必要欄位是空字串。"""

    api_type: APIType
    seq: int
    model: type
    field: str


def _make_row(source: APIType, kind: CredentialType):
    def make(credential_id: int):
        if kind is CredentialType.Id_Secret:
            return IdentifierSecret(
                credential_id=credential_id, client_id=f"{source.name}-id", client_secret=f"{source.name}-secret"
            )
        return AccessToken(credential_id=credential_id, access_token=f"{source.name}-token", expires_at=None)

    return make


@pytest.fixture(scope="session")
def template_db():
    with h.child_database() as db:
        for source, seq, kind in _EXTRA:
            db.add_credential(source, seq, kind, _make_row(source, kind))
        yield db
        _dropper.shutdown(wait=True)


def _clone(template: h.ChildDB) -> h.ChildDB:
    parent = sqldb.engine.url
    name = f"{parent.database}{temp_db.CHILD_INFIX}{secrets.token_hex(4)}"
    admin = create_engine(parent.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{template.name}"'))
    admin.dispose()
    return h.ChildDB(parent.set(database=name))


#: 刪資料庫要等 Postgres 結束該資料庫的所有連線，單次可達數秒；丟到背景，session 結束前等它們做完
_dropper = ThreadPoolExecutor(max_workers=4)


def _drop(db: h.ChildDB) -> None:
    db.engine.dispose()
    _dropper.submit(_drop_now, db)


def _drop_now(db: h.ChildDB) -> None:
    admin = create_engine(db.url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db.name}" WITH (FORCE)'))
    admin.dispose()


def _apply(db: h.ChildDB, change: Missing | Blank) -> None:
    if isinstance(change, Missing):
        db.delete_credential(change.api_type, change.seq, *TOKEN_MODELS)
        return
    with Session(db.engine) as session:
        credential = session.exec(
            select(Credential).where(Credential.source == change.api_type, Credential.source_seq == change.seq)
        ).one()
        row = session.exec(select(change.model).where(change.model.credential_id == credential.id)).one()
        setattr(row, change.field, "")
        session.add(row)
        session.commit()


@contextmanager
def _swapped(url: str | None) -> Iterator[None]:
    """`url=None`：只重設、不初始化（測「尚未初始化」）。結束時還原 pytest session 的資料庫。"""
    original = sqldb.engine.url.render_as_string(hide_password=False)
    runtime._reset()
    try:
        if url is not None:
            runtime.init(runtime.Entry.TEST, database_url=url)
        yield
    finally:
        runtime._reset()
        runtime.init(runtime.Entry.TEST, database_url=original)


@pytest.fixture
def uninitialized() -> Iterator[None]:
    with _swapped(None):
        yield


@pytest.fixture
def start(template_db) -> Iterator[Callable[..., h.ChildDB]]:
    """`start(*changes) -> 子資料庫`：複製範本、套用 Missing／Blank，以它重新初始化 runtime；每個測試只能呼叫一次。"""
    cleanup: list = []

    def _start(*changes: Missing | Blank) -> h.ChildDB:
        assert not cleanup, "每個測試只能呼叫一次 start()"
        db = _clone(template_db)
        for change in changes:
            _apply(db, change)
        swap = _swapped(db.dsn)
        swap.__enter__()
        cleanup.extend([swap, db])
        return db

    yield _start
    if cleanup:
        swap, db = cleanup
        try:
            swap.__exit__(None, None, None)
        finally:
            _drop(db)
