"""伺服器管理後台 W-02：後台警告、禁言、踢出、停權（假 Discord，真實 PostgreSQL，走真的 punish）。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import moderation, sclient
from starlib.database import UserModerate, WarningType
from starServer.dashboard import warnings
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session
from tests.helpers.dashboard_guilds import g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot

pytestmark = pytest.mark.usefixtures("dashboard_env")

KICK = 0x2
BAN = 0x4
MANAGE_MESSAGES = 0x2000
MODERATE = 0x10000000000
ALL = KICK | BAN | MANAGE_MESSAGES | MODERATE
URL = f"/dashboard/guilds/{GUILD_ID}/warnings"
ME = int(USER_ID)
ALICE = 8002
STRANGER = 9001
BOT_USER = 8100
CHANNEL = 700


def http_error(cls=discord.HTTPException):
    status = {discord.Forbidden: 403, discord.NotFound: 404}.get(cls, 500)
    return cls(SimpleNamespace(status=status, reason="x"), "boom")


def make_member(uid: int, name: str, bot: bool = False):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.name, m.display_name, m.mention = uid, bot, name, name, f"<@{uid}>"
    m.global_name = None
    m.display_avatar = SimpleNamespace(url=f"https://cdn/{uid}.png")
    m.timeout_for, m.kick = AsyncMock(), AsyncMock()
    return m


def make_user(uid: int, name: str = "outsider"):
    u = MagicMock(spec=discord.User)
    u.id, u.bot, u.name, u.mention = uid, False, name, f"<@{uid}>"
    u.display_avatar = SimpleNamespace(url=f"https://cdn/{uid}.png")
    return u


def make_channel(cid: int, name: str, valid: bool = True):
    c = MagicMock(spec=discord.TextChannel)
    c.id, c.name, c.position, c.type = cid, name, cid, discord.ChannelType.text
    perms = SimpleNamespace(view_channel=valid, send_messages=valid, embed_links=valid, read_message_history=True)
    c.permissions_for = MagicMock(return_value=perms)
    c.send = AsyncMock()
    return c


class FakeGuild(MagicMock):
    pass


def make_guild():
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.me = make_member(1, "bot")
    guild.by_id = {
        m.id: m
        for m in (make_member(ME, "admin"), make_member(ALICE, "alice"), make_member(BOT_USER, "somebot", bot=True))
    }
    guild.members = list(guild.by_id.values())
    guild.get_member = lambda uid: guild.by_id.get(uid)
    guild.channels = {CHANNEL: make_channel(CHANNEL, "公告"), 701: make_channel(701, "沒權限", valid=False)}
    guild.get_channel = lambda cid: guild.channels.get(cid)
    guild.text_channels = list(guild.channels.values())
    guild.ban, guild.fetch_ban = AsyncMock(), AsyncMock(side_effect=http_error(discord.NotFound))
    return guild


@pytest.fixture
def client(discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", ALL)]
    guild = make_guild()
    bot = fake_bot(guild)
    bot.get_guild = lambda gid: guild if gid == GUILD_ID else None
    bot.get_user = lambda uid: None
    bot.fetch_user = AsyncMock(side_effect=lambda uid: make_user(uid) if uid == STRANGER else _raise_not_found())
    monkeypatch.setattr(warnings, "sqldb", repo)
    monkeypatch.setattr(sclient, "bot", bot)
    monkeypatch.setattr(moderation.sclient, "sqldb", repo, raising=False)
    moderation.register_after_warning(None)
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo, c.guild, c.discord_env = repo, guild, discord_env  # pyright: ignore[reportAttributeAccessIssue]
    yield c
    moderation.register_after_warning(None)


def _raise_not_found():
    raise http_error(discord.NotFound)


def records(client) -> list[UserModerate]:
    return client.repo.get_warnings(ALICE, GUILD_ID) + client.repo.get_warnings(STRANGER, GUILD_ID)


def post(client, **body):
    return client.post(URL, json={"reason": "理由", **body}, headers={"Origin": FRONTEND})


class TestPermission:
    @pytest.mark.parametrize(
        ("kind", "bit", "extra"),
        [
            ("timeout", MODERATE, {"duration_seconds": 600}),
            ("ban", BAN, {}),
        ],
    )
    def test_each_kind_needs_its_own_permission(self, client, kind, bit, extra):
        client.discord_env.guilds = [
            g(str(GUILD_ID), "guild", ALL & ~bit | 0x10)
        ]  # 缺該權限，另給 Manage Guild 以能進入
        response = post(client, kind=kind, user_id=str(ALICE), **extra)
        assert response.status_code == 403
        assert response.json()["error"] == "no_permission"
        assert records(client) == []
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", bit)]
        assert post(client, kind=kind, user_id=str(ALICE), **extra).status_code == 200


class TestTargets:
    @pytest.mark.parametrize("who", [BOT_USER])
    def test_bot_and_self_are_refused(self, client, who):
        body = post(client, kind="warning", user_id=str(who)).json()
        assert body["result"]["ok"] is False
        assert body["result"]["error"] in ("不能對機器人執行", "不能對自己執行")
        assert client.repo.get_warnings(who, GUILD_ID) == []


class TestRecord:
    def test_warning_writes_guild_only_record_with_actor(self, client):
        body = post(client, kind="warning", user_id=str(ALICE), reason="  吵架  ").json()
        row = client.repo.get_warnings(ALICE, GUILD_ID)[0]
        assert body["result"]["warning_id"] == row.warning_id
        assert (row.reason, row.guild_only, row.moderate_user, row.moderate_type) == (
            "吵架",
            True,
            ME,
            WarningType.Warning,
        )

    def test_cross_guild_flag(self, client):
        post(client, kind="warning", user_id=str(ALICE), cross_guild=True)
        assert client.repo.get_warnings(ALICE, GUILD_ID)[0].guild_only is False

    def test_kick_forbidden_shows_error_and_writes_nothing(self, client):
        client.guild.by_id[ALICE].kick.side_effect = http_error(discord.Forbidden)
        body = post(client, kind="kick", user_id=str(ALICE)).json()
        assert body["result"]["ok"] is False
        assert "位階" in body["result"]["error"]
        assert records(client) == []


class TestValidation:
    @pytest.mark.parametrize("seconds", [0, 604801])
    def test_timeout_duration_bounds(self, client, seconds):
        response = post(client, kind="timeout", user_id=str(ALICE), duration_seconds=seconds)
        assert response.status_code == 400
        assert response.json()["fields"][0]["path"] == "duration_seconds"


class TestAnnounce:
    def test_failed_punish_does_not_announce(self, client):
        client.guild.by_id[ALICE].kick.side_effect = http_error(discord.Forbidden)
        body = post(client, kind="kick", user_id=str(ALICE), announce_channel_id=str(CHANNEL)).json()
        assert body["announce_error"] is None
        client.guild.channels[CHANNEL].send.assert_not_awaited()


class TestRemove:
    def _add(self, client, guild_id=GUILD_ID, kind=WarningType.Ban) -> int:
        return client.repo.add_warning(ALICE, kind, ME, guild_id, datetime.now(UTC), "理由")

    def _delete(self, client, warning_id: int):
        return client.delete(f"{URL}/{warning_id}", headers={"Origin": FRONTEND})

    def test_without_any_of_them_is_403(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MODERATE | 0x10)]
        wid = self._add(client)
        response = self._delete(client, wid)
        assert response.status_code == 403
        assert response.json()["error"] == "no_permission"
        assert client.repo.get_warning(wid) is not None

    def test_other_guild_record_is_403_and_kept(self, client):
        wid = self._add(client, guild_id=GUILD_ID + 1)
        response = self._delete(client, wid)
        assert response.status_code == 403
        assert response.json()["error"] == "not_this_guild"
        assert client.repo.get_warning(wid) is not None
