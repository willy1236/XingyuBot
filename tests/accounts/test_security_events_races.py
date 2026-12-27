"""登出事件與登入交錯的時序、重啟後的撤銷（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import threading
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, event
from sqlmodel import Session, select

from starlib import sqldb
from starlib.database import RevokedOidcSid
from starServer.dashboard import domalyze_login, security_events, session
from tests.accounts.oidc_helpers import (  # noqa: F401  server 是 fixture
    alive,
    callback,
    deliver,
    link,
    login,
    new_client,
    revocation,
    select_discord,
    server,
    session_rows,
)


@pytest.fixture(autouse=True)
def _no_revocations():
    yield
    with Session(sqldb.engine) as s:
        s.exec(delete(RevokedOidcSid))
        s.commit()


def test_revocation_before_the_callback_outlasts_the_pick_screen(server, monkeypatch):
    """授權碼與選擇畫面各用掉接近 10 分鐘：事件送達 599 秒後 callback，再過 599 秒才選擇。"""
    link(server, "multi")
    elapsed = [0.0]
    real_now, real_monotonic = session._now, domalyze_login.time.monotonic
    monkeypatch.setattr(session, "_now", lambda: real_now() + timedelta(seconds=elapsed[0]))
    monkeypatch.setattr(domalyze_login, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + elapsed[0]))
    assert deliver(revocation(server, server.sid)).status_code == 202
    client = new_client()

    elapsed[0] = 599.0
    callback(client, server)
    elapsed[0] = 1198.0
    selected = select_discord(client)

    assert selected.status_code == 401, selected.text
    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []


def restart() -> None:
    """丟掉登入相關模組的所有程序內狀態，等同網站重啟。"""
    for module in (session, domalyze_login, security_events):
        for name, value in vars(module).items():
            if name.startswith("_") and not name.startswith("__") and isinstance(value, (dict, set)):
                value.clear()


@pytest.mark.parametrize("path", ["single", "discordless"])
def test_revocation_survives_a_restart_before_the_callback(server, path):
    link(server, path)
    assert deliver(revocation(server, server.sid)).status_code == 202

    restart()
    client = new_client()
    callback(client, server)

    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []


def test_revocation_arriving_while_the_session_is_written_still_ends_it(server):
    """撤銷在「已查過沒撤銷」與「session 寫入」之間送達。"""
    link(server)
    sid = server.sid
    delivered: list[int] = []
    revoker = threading.Thread(target=lambda: delivered.append(deliver(revocation(server, sid)).status_code))

    def revoke_first(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO credentials.dashboard_session") and revoker.ident is None:
            revoker.start()
            # 撤銷要等寫入提交才能完成；沒有互斥時會在這裡就做完
            revoker.join(timeout=1.0)

    event.listen(sqldb.engine, "before_cursor_execute", revoke_first)
    try:
        client = new_client()
        callback(client, server)
    finally:
        event.remove(sqldb.engine, "before_cursor_execute", revoke_first)
    revoker.join(timeout=10.0)

    assert delivered == [202]
    assert not alive(client)
    assert session_rows(server.account_id) == []


def test_expired_revocations_are_removed_by_the_next_event(server, monkeypatch):
    old_sid, new_sid = str(uuid4()), str(uuid4())
    assert deliver(revocation(server, old_sid)).status_code == 202
    real_now = session._now
    monkeypatch.setattr(session, "_now", lambda: real_now() + session.REVOCATION_TTL + timedelta(seconds=1))

    assert deliver(revocation(server, new_sid)).status_code == 202

    with Session(sqldb.engine) as s:
        assert s.exec(select(RevokedOidcSid.oidc_sid)).all() == [new_sid]


@pytest.mark.parametrize("subject_format", ["iss_sub", "account", None])
def test_sid_is_only_read_from_an_opaque_subject(server, subject_format):
    client, sid = login(server)
    subject = {"id": sid} if subject_format is None else {"format": subject_format, "id": sid}

    res = deliver(revocation(server, sid, sub_id=subject))

    assert res.status_code == 400, res.text
    assert alive(client)


def test_session_deleted_while_being_renewed_is_unauthorized(server):
    """/dashboard/me 讀到 session 後、更新最後使用時間前，登出事件刪掉了它。"""
    client, sid = login(server)
    delivered: list[int] = []

    def delete_first(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE credentials.dashboard_session SET last_used_at") and not delivered:
            delivered.append(0)
            revoker = threading.Thread(
                target=lambda: delivered.__setitem__(0, deliver(revocation(server, sid)).status_code)
            )
            revoker.start()
            revoker.join(timeout=10.0)

    event.listen(sqldb.engine, "before_cursor_execute", delete_first)
    try:
        res = client.get("/dashboard/me")
    finally:
        event.remove(sqldb.engine, "before_cursor_execute", delete_first)

    assert delivered == [202]
    assert res.status_code == 401, res.text
