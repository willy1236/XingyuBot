"""伺服器管理後台：伺服器清單與權限判斷（假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starServer.dashboard import guilds
from tests.helpers.dashboard_auth import USER_ID, make_app, make_session
from tests.helpers.dashboard_guilds import (
    ADMIN,
    BAN,
    MANAGE_CHANNELS,
    MANAGE_GUILD,
    MANAGE_ROLES,
    bot_guild,
    discord,  # noqa: F401  (fixture)
    member,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


# ====== 假 bot（成員快取） ======


def fake_bot(guild_list=(), ready: bool = True):
    pool = ThreadPoolExecutor(max_workers=1)
    by_id = {x.id: x for x in guild_list}
    return SimpleNamespace(
        is_ready=lambda: ready,
        guilds=list(guild_list),
        get_guild=by_id.get,
        submit=lambda coro: pool.submit(asyncio.run, coro),
    )


# ====== GET /dashboard/guilds ======
class TestListEndpoint:
    @pytest.fixture
    def client(self, repo, dashboard_env) -> TestClient:
        make_session(repo)
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        return c

    def test_only_bot_guilds_user_can_enter_sorted(self, client, monkeypatch):
        icon = "https://cdn.discordapp.com/icons/8/a_abc.gif"
        bot_guilds = [
            bot_guild(1, "banana", [member(USER_ID, MANAGE_CHANNELS)]),
            bot_guild(2, "Apple", [member(USER_ID, ADMIN)]),
            bot_guild(3, "cherry", [member(USER_ID, MANAGE_GUILD)]),
            bot_guild(8, "hotel", [member(USER_ID)], owner_id=int(USER_ID), icon=icon),  # 擁有者
            bot_guild(9, "india", [member(USER_ID, BAN)]),
            bot_guild(10, "juliet", [member(USER_ID, MANAGE_ROLES)]),
            bot_guild(11, "kilo", [member(USER_ID, 0x400)]),  # 只有 View Channel → 不出現
            bot_guild(12, "lima", [member("42", ADMIN)]),  # 不是成員 → 不出現
        ]
        monkeypatch.setattr(sclient, "bot", fake_bot(bot_guilds))
        res = client.get("/dashboard/guilds")
        assert res.status_code == 200
        body = res.json()
        assert list(body) == ["guilds"]
        assert [x["name"] for x in body["guilds"]] == ["Apple", "banana", "cherry", "hotel", "india", "juliet"]
        assert body["guilds"][3] == {"id": "8", "name": "hotel", "icon_url": icon}
        assert body["guilds"][0]["icon_url"] is None

    def test_reflects_bot_state_every_request(self, client, monkeypatch):
        """權限被拔掉或 bot 被踢出，下一次請求就反映，不經過快取。"""
        guild = bot_guild(1, "a", [member(USER_ID, MANAGE_CHANNELS)])
        monkeypatch.setattr(sclient, "bot", fake_bot([guild]))
        assert [x["id"] for x in client.get("/dashboard/guilds").json()["guilds"]] == ["1"]
        guild.get_member = {int(USER_ID): member(USER_ID)}.get
        assert client.get("/dashboard/guilds").json() == {"guilds": []}
        guild.get_member = {int(USER_ID): member(USER_ID, MANAGE_CHANNELS)}.get
        monkeypatch.setattr(sclient, "bot", fake_bot([]))
        assert client.get("/dashboard/guilds").json() == {"guilds": []}


# ====== guild_perms ======


class TestPermissionBits:
    def test_permission_bits_match_discord_docs(self):
        assert guilds.KICK_MEMBERS == 1 << 1
        assert guilds.BAN_MEMBERS == 1 << 2
        assert guilds.MANAGE_MESSAGES == 1 << 13
        assert guilds.MANAGE_ROLES == 1 << 28
        assert guilds.MODERATE_MEMBERS == 1 << 40
