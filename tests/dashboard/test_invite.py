"""伺服器管理後台：從後台經統一邀請流程邀請 bot（假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from starlib import sclient
from starlib.database import DashboardSession, OAuthToken
from starlib.oauth import DiscordOAuth
from starServer.dashboard import invite
from tests.helpers.dashboard_auth import (
    FRONTEND,
    STATE,
    USER_ID,
    encode_cookie,
    make_app,
    make_session,
    set_cookies,
)
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_GUILD, g

pytestmark = pytest.mark.usefixtures("dashboard_env")

GUILD = "1001"
OTHER_USER = "222222222222222222"


class FakeBot:
    def __init__(self, guild_ids=(), ready=True):
        self.guilds_ids = set(guild_ids)
        self.ready = ready
        self._pool = ThreadPoolExecutor(max_workers=1)

    def is_ready(self):
        return self.ready

    @property
    def guilds(self):
        return [SimpleNamespace(id=int(i)) for i in self.guilds_ids]

    def get_guild(self, gid):
        return SimpleNamespace(id=gid) if str(gid) in self.guilds_ids else None

    def submit(self, coro):
        return self._pool.submit(asyncio.run, coro)


@pytest.fixture
def env(monkeypatch, discord_env, repo, dashboard_env):
    monkeypatch.setattr(invite, "WAIT_SECONDS", 0.3)
    monkeypatch.setattr(invite, "POLL_INTERVAL", 0.05)
    monkeypatch.setattr(sclient, "bot", FakeBot({GUILD}))
    discord_env.guilds = [g(GUILD, "guild", MANAGE_GUILD | MANAGE_CHANNELS)]

    async def must_not_exchange(self, code):
        raise AssertionError("後台邀請不該交換 code")

    monkeypatch.setattr(DiscordOAuth, "exchange_code", must_not_exchange)


def client_with_session(repo, user_id=USER_ID) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    make_session(repo, user_id=user_id)
    c.cookies.set("dashboard_session", "sid")
    return c


def callback(client: TestClient, guild_id: str | None = GUILD, **params):
    client.cookies.set("dashboard_oauth", encode_cookie(purpose="invite", next="/dashboard"))
    query = {"code": "c", "state": STATE, **params}
    if guild_id:
        query["guild_id"] = guild_id
    return client.get("/oauth/discord", params=query)


# ====== 統一邀請入口 /to/discordbot ======


# ====== 回到 /oauth/discord ======
class TestInviteCallback:
    def test_manager_goes_to_guild_page(self, env, repo):
        res = callback(client_with_session(repo))
        assert res.headers["location"] == f"{FRONTEND}/dashboard/guilds/{GUILD}"

    def test_without_entry_permission_gets_notice(self, env, repo, discord_env):
        discord_env.guilds = [g(GUILD, "guild", 0x400)]  # 只有 View Channel
        res = callback(client_with_session(repo))
        assert res.headers["location"] == f"{FRONTEND}/dashboard/guilds?notice=need_permissions"

    def test_session_account_decides_and_session_unchanged(self, env, repo, discord_env):
        """Discord 邀請頁登入哪個帳號都不影響：以 session 的帳號判斷權限，session 不換。"""
        c = client_with_session(repo, user_id=OTHER_USER)
        discord_env.guilds = [g(GUILD, "guild", 0x400)]
        res = callback(c)
        assert res.headers["location"] == f"{FRONTEND}/dashboard/guilds?notice=need_permissions"
        assert "dashboard_session=" not in "".join(set_cookies(res))
        repo.session.expire_all()
        assert repo.session.get(DashboardSession, "sid", populate_existing=True).discord_user_id == OTHER_USER

    def test_no_session_goes_to_login(self, env, repo):
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        res = callback(c)
        assert res.headers["location"] == f"{FRONTEND}/dashboard-login?next=%2Fdashboard%2Fguilds"
        assert "dashboard_session=" not in "".join(set_cookies(res))

    def test_no_token_saved(self, env, repo, dashboard_env):
        callback(client_with_session(repo))
        rows = repo.session.exec(
            select(OAuthToken).where(
                OAuthToken.client_credential_id == dashboard_env.credential_id, OAuthToken.user_id == USER_ID
            )
        ).all()
        assert rows == []
