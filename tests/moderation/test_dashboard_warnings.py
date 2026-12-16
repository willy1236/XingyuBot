"""伺服器管理後台 W-01：警告紀錄清單、篩選、警告單、成員跨群紀錄與成員搜尋（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import UserModerate, WarningType
from starlib.utils import nowtz
from starServer.dashboard import warnings
from tests.helpers.dashboard_auth import make_app, make_session
from tests.helpers.dashboard_guilds import g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot

pytestmark = pytest.mark.usefixtures("dashboard_env")

BAN_MEMBERS = 0x4
URL = f"/dashboard/guilds/{GUILD_ID}/warnings"
OTHER_GUILD = GUILD_ID + 1
MOD = 8001
ALICE = 8002
BOB = 8003
LEFT = 8004


def _member(uid: int, name: str, username: str):
    return SimpleNamespace(
        id=uid,
        display_name=name,
        name=username,
        global_name=None,
        display_avatar=SimpleNamespace(url=f"https://cdn/{uid}.png"),
    )


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.name = "測試伺服器"
        self.members = [_member(MOD, "管理員", "mod"), _member(ALICE, "愛麗絲", "alice"), _member(BOB, "鮑伯", "bob")]

    def get_member(self, uid: int):
        return next((m for m in self.members if m.id == uid), None)


def _bot(guild):
    bot = fake_bot(guild)
    bot.get_user = lambda uid: None
    bot.get_guild = lambda gid: guild if gid == GUILD_ID else None
    return bot


@pytest.fixture
def client(discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", BAN_MEMBERS)]
    monkeypatch.setattr(warnings, "sqldb", repo)
    monkeypatch.setattr(sclient, "bot", _bot(FakeGuild()))
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    c.monkeypatch = monkeypatch  # pyright: ignore[reportAttributeAccessIssue]
    return c


def add_record(
    client,
    *,
    target=ALICE,
    kind=WarningType.Warning,
    guild=GUILD_ID,
    guild_only=True,
    reason="原因",
    minutes_ago=0,
    last_time=None,
) -> UserModerate:
    row = UserModerate(
        discord_id=target,
        moderate_type=kind,
        moderate_user=MOD,
        create_guild=guild,
        create_time=nowtz().replace(microsecond=0) - timedelta(minutes=minutes_ago),
        reason=reason,
        last_time=last_time,
        guild_only=guild_only,
        officially_given=False,
    )
    client.repo.add(row)
    return row


class TestPermission:
    def test_ban_only_user_can_view(self, client):
        assert client.get(URL).status_code == 200

    def test_no_entry_permission_is_403(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", 0)]
        assert client.get(URL).status_code == 403
        assert client.get(f"{URL}/member-search", params={"q": "a"}).status_code == 403
        assert client.get(f"{URL}/members/{ALICE}").status_code == 403


class TestList:
    def test_only_this_guild_records(self, client):
        add_record(client, reason="別處", guild=OTHER_GUILD, guild_only=False)
        add_record(client, reason="這裡")
        assert [r["reason"] for r in client.get(URL).json()["warnings"]] == ["這裡"]


class TestMemberRecords:
    def test_cross_guild_plus_this_guild_only(self, client):
        add_record(client, target=ALICE, guild=OTHER_GUILD, guild_only=False, reason="別處跨群")
        add_record(client, target=ALICE, guild=OTHER_GUILD, guild_only=True, reason="別處僅限該處")
        add_record(client, target=ALICE, guild=GUILD_ID, guild_only=True, reason="本處僅限本處")
        add_record(client, target=BOB, guild=GUILD_ID, reason="別人")
        body = client.get(f"{URL}/members/{ALICE}").json()
        assert body["member"]["name"] == "愛麗絲"
        assert {r["reason"] for r in body["warnings"]} == {"別處跨群", "本處僅限本處"}
        by_reason = {r["reason"]: r for r in body["warnings"]}
        assert by_reason["別處跨群"]["this_guild"] is False
        assert by_reason["別處跨群"]["cross_guild"] is True
