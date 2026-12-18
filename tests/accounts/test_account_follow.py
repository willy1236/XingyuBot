"""後台 session 的析域帳號跟隨：Discord 登入時反查、每 60 秒重新確認、auth server 不可用時沿用（假 auth server，真實 PostgreSQL）。"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from starlib.database import DashboardSession
from starlib.identity import Account, LinkedPassport
from starServer.dashboard import session
from starServer.dashboard.session import SessionInfo, require_session
from tests.helpers.dashboard_auth import USER_ID, login, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

OTHER_DISCORD = 99


def account(username="alice", discord_ids=(int(USER_ID),), suspended=False, account_id=None) -> Account:
    return Account(
        account_id=account_id or uuid4(),
        username=username,
        roles=(),
        suspended=suspended,
        discord_passports=tuple(LinkedPassport(str(i), None) for i in discord_ids),
    )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=c.monotonic))
    return c


@pytest.fixture
def directory(dashboard_env):
    return dashboard_env.directory


@pytest.fixture
def client(repo, clock) -> TestClient:
    app = make_app()

    @app.get("/dashboard/probe-session")
    async def probe(info: SessionInfo = Depends(require_session)):
        return {
            "account_id": None if info.account_id is None else str(info.account_id),
            "username": info.account_username,
            "discord_ids": list(info.discord_ids),
            "stale": info.stale,
        }

    c = TestClient(app, base_url="https://testserver", follow_redirects=False)
    make_session(repo)
    c.cookies.set("dashboard_session", "sid")
    return c


def me(client):
    return client.get("/dashboard/me").json()["account"]


def probe(client):
    return client.get("/dashboard/probe-session").json()


def db_account_id(repo, session_id="sid"):
    repo.session.expire_all()
    return repo.session.get(DashboardSession, session_id, populate_existing=True).account_id


class TestLogin:
    def test_login_succeeds_when_auth_server_down(self, spy, directory, clock):
        directory.unavailable = True
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        r = login(c, spy)
        assert r.status_code == 307
        assert me(c) is None


class TestFollow:
    @pytest.mark.parametrize("change", ["suspended", "unlinked"])
    def test_suspended_or_unlinked_drops_account(self, client, directory, clock, repo, change):
        directory.accounts[int(USER_ID)] = account()
        assert me(client) == {"username": "alice"}
        if change == "suspended":
            directory.accounts[int(USER_ID)] = account(suspended=True)
        else:
            del directory.accounts[int(USER_ID)]
        clock.now += 61
        assert me(client) is None
        assert client.get("/dashboard/me").status_code == 200  # session 照常可用
        assert db_account_id(repo) is None

    def test_unavailable_keeps_previous_and_backs_off(self, client, directory, clock):
        acc = account(discord_ids=(OTHER_DISCORD, int(USER_ID)))
        directory.accounts[int(USER_ID)] = acc
        probe(client)
        directory.unavailable = True
        clock.now += 61
        result = probe(client)
        assert result["account_id"] == str(acc.account_id) and result["username"] == "alice"
        assert result["discord_ids"] == [OTHER_DISCORD, int(USER_ID)] and result["stale"] is True
        calls = directory.calls
        clock.now += 30
        probe(client)
        clock.now += 20  # 距離失敗 50 秒，仍在 backoff 內
        probe(client)
        assert directory.calls == calls
