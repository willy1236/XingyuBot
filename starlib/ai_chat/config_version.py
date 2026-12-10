"""設定版本：版本識別碼與版本內容快照。

版本分兩層：全域版本（`base_version`，與伺服器無關的設定），以及再加上伺服器補充說明與是否提供 Minecraft 的完整版本。
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select

from starlib.database import AIConfigVersion, sqldb
from starlib.utils import nowtz

_log = logging.getLogger(__name__)

#: 快照裡各伺服器自己的部分，全域版本不含
_SERVER_KEYS = ("supplement", "serves_mcserver")
#: 已確定寫進 DB 的版本，不再查
_stored: set[str] = set()


def digest(content: dict) -> str:
    """固定序列化後的 SHA-256 前 12 碼。"""
    text = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def register(base: dict[str, Any], supplement: str | None, serves_mcserver: bool) -> str:
    """回傳完整版本；第一次看到的版本寫入 DB（同步，放 thread）。DB 失敗只記 log，版本照樣回傳。"""
    base_version = digest(base)
    server = {"supplement": supplement, "serves_mcserver": serves_mcserver}
    version = digest({"base_version": base_version, **server})
    if version in _stored:
        return version
    try:
        sqldb.session.execute(
            insert(AIConfigVersion)
            .values(version=version, base_version=base_version, first_seen_at=nowtz(), snapshot={**base, **server})
            .on_conflict_do_nothing(index_elements=["version"])
        )
        sqldb.commit()
    except Exception:
        _log.exception("config version write failed", extra={"version": version})
        # 連 session 都拿不到時 rollback 也會失敗，版本仍要回傳
        with suppress(Exception):
            sqldb.session.rollback()
    else:
        _stored.add(version)
    return version


def base_versions(session: Session, versions: set[str]) -> dict[str, str]:
    """完整版本 → 全域版本；查不到的版本不在結果裡。"""
    if not versions:
        return {}
    stmt = select(AIConfigVersion.version, AIConfigVersion.base_version).where(
        col(AIConfigVersion.version).in_(versions)
    )
    return dict(session.exec(stmt).all())


@dataclass(frozen=True)
class Version:
    version: str
    base_version: str
    first_seen_at: datetime


@dataclass(frozen=True)
class Content:
    version: str
    base_version: str
    first_seen_at: datetime
    snapshot: dict[str, Any]


def list_all(session: Session) -> list[Version]:
    """所有完整版本，新的在前。"""
    stmt = select(AIConfigVersion.version, AIConfigVersion.base_version, AIConfigVersion.first_seen_at).order_by(
        col(AIConfigVersion.first_seen_at).desc(), col(AIConfigVersion.version)
    )
    return [Version(*row) for row in session.exec(stmt).all()]


def get_content(session: Session, version: str) -> Content | None:
    """版本內容；兩層版本都接受。全域版本的內容不含伺服器自己的部分，時間取底下最早的。"""
    row = session.get(AIConfigVersion, version, populate_existing=True)
    if row is not None:
        return Content(row.version, row.base_version, row.first_seen_at, row.snapshot)
    stmt = (
        select(AIConfigVersion)
        .where(AIConfigVersion.base_version == version)
        .order_by(col(AIConfigVersion.first_seen_at))
        .limit(1)
    )
    row = session.exec(stmt).first()
    if row is None:
        return None
    shared = {k: v for k, v in row.snapshot.items() if k not in _SERVER_KEYS}
    return Content(version, version, row.first_seen_at, shared)
