"""伺服器管理後台 P-01：私人頻道大廳與頻道清單（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import TicketChannel, TicketChannelLobby
from starServer.dashboard import tickets
from tests.helpers.dashboard_auth import make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_ROLES, g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/tickets"
ALL_CHANNEL_PERMS = dict(view_channel=True, read_message_history=True, send_messages=True, embed_links=True)
ALL_CATEGORY_PERMS = dict(manage_channels=True, manage_roles=True, manage_messages=True)

# 測試資料用不會與真實資料重疊的大 ID，伺服器也用自己的 ID（GUILD_ID 沒有真實資料）
LOBBY_A = 8_900_000_000_000_001
LOBBY_B = 8_900_000_000_000_002
CATEGORY_A = 8_900_000_000_000_101
CATEGORY_B = 8_900_000_000_000_102
MESSAGE_A = 8_900_000_000_000_201
MESSAGE_B = 8_900_000_000_000_202
ROLE_1 = 8_900_000_000_000_301
T1, T2, T3 = 8_900_000_000_000_401, 8_900_000_000_000_402, 8_900_000_000_000_403
BASE = datetime(2026, 1, 1, tzinfo=UTC)


class FakeChannel:
    def __init__(
        self,
        cid: int,
        name: str,
        type=discord.ChannelType.text,
        position: int = 0,
        category_position: int | None = None,
        **perms,
    ):
        self.id = cid
        self.name = name
        self.type = type
        self.position = position
        self.category = SimpleNamespace(position=category_position) if category_position is not None else None
        self.perms = perms
        self.messages: set[int] = set()
        self.fetch_error: Exception | None = None

    def permissions_for(self, _member):
        return SimpleNamespace(**self.perms)

    async def fetch_message(self, mid: int):
        if self.fetch_error is not None:
            raise self.fetch_error
        if mid not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown message")
        return SimpleNamespace(id=mid)


def lobby_channel(cid: int, name: str, position: int = 0, **perms) -> FakeChannel:
    c = FakeChannel(cid, name, position=position, category_position=0, **{**ALL_CHANNEL_PERMS, **perms})
    return c


def category(cid: int, name: str, **perms) -> FakeChannel:
    return FakeChannel(cid, name, type=discord.ChannelType.category, **{**ALL_CATEGORY_PERMS, **perms})


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.unavailable = False
        self.me = SimpleNamespace()
        a = lobby_channel(LOBBY_A, "開單", position=1)
        a.messages.add(MESSAGE_A)
        b = lobby_channel(LOBBY_B, "檢舉", position=0)
        b.messages.add(MESSAGE_B)
        self.channels = {
            LOBBY_A: a,
            LOBBY_B: b,
            CATEGORY_A: category(CATEGORY_A, "客服"),
            CATEGORY_B: category(CATEGORY_B, "檢舉區"),
        }
        self.roles = {ROLE_1: SimpleNamespace(id=ROLE_1, name="客服人員")}
        self.members = {7: SimpleNamespace(display_name="小明"), 8: SimpleNamespace(display_name="管理員")}

    def get_channel(self, cid: int):
        return self.channels.get(cid)

    def get_role(self, rid: int):
        return self.roles.get(rid)

    def get_member(self, uid: int):
        return self.members.get(uid)


def add_lobby(repo, cid=LOBBY_A, message=MESSAGE_A, category_id: int | None = CATEGORY_A, guild_id=GUILD_ID, **kw):
    repo.merge(
        TicketChannelLobby(
            channel_id=cid, category_id=1, guild_id=guild_id, message_id=message, ticket_category_id=category_id, **kw
        )
    )


def add_ticket(
    repo, cid: int, lobby: int | None, *, creator=7, minutes=0, closed=False, number=None, guild_id=GUILD_ID
):
    repo.merge(
        TicketChannel(
            channel_id=cid,
            guild_id=guild_id,
            creator_id=creator,
            created_at=BASE.replace(minute=minutes),
            closed_at=BASE.replace(hour=5) if closed else None,
            closer_id=8 if closed else None,
            lobby_channel_id=lobby,
            number=number,
        )
    )


@pytest.fixture
def client(discord_env, dashboard_env, repo, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
    monkeypatch.setattr(tickets, "sqldb", repo)
    guild = FakeGuild()
    monkeypatch.setattr(sclient, "bot", fake_bot(guild))
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.guild = guild  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    return c


def get(client) -> dict:
    r = client.get(URL)
    assert r.status_code == 200, r.text
    return r.json()


class TestAccess:
    def test_manage_roles_only_is_forbidden(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_ROLES)]
        assert client.get(URL).status_code == 403


class TestLobbies:
    def test_removed_and_other_guild_hidden(self, client):
        add_lobby(client.repo, removed_at=BASE)
        add_lobby(client.repo, cid=LOBBY_B, message=MESSAGE_B, category_id=CATEGORY_B, guild_id=GUILD_ID + 1)
        assert get(client)["lobbies"] == []


class TestTickets:
    def test_deleted_in_discord_removed_from_list_and_db(self, client):
        add_lobby(client.repo)
        client.guild.channels[T1] = FakeChannel(T1, "ticket-1")
        add_ticket(client.repo, T1, LOBBY_A)
        add_ticket(client.repo, T2, LOBBY_A)  # T2 不在 Discord
        add_ticket(client.repo, T3, None)  # T3 不在 Discord
        body = get(client)
        assert [t["channel"]["id"] for t in body["lobbies"][0]["tickets"]] == [str(T1)]
        assert body["lobbies"][0]["ticket_count"] == 1
        assert body["unassigned"] == []
        assert client.repo.get_ticket_channel(T1) is not None
        assert client.repo.get_ticket_channel(T2) is None
        assert client.repo.get_ticket_channel(T3) is None

    def test_unavailable_guild_returns_503_and_keeps_records(self, client):
        """伺服器 unavailable 時頻道快取是空的：不能當成已刪除而刪紀錄"""
        add_lobby(client.repo)
        add_ticket(client.repo, T1, LOBBY_A)
        client.guild.unavailable = True
        client.guild.channels.clear()
        r = client.get(URL)
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert client.repo.get_ticket_channel(T1) is not None

    def test_other_guild_untouched(self, client):
        add_ticket(client.repo, T1, None, guild_id=GUILD_ID + 1)  # 另一個伺服器，頻道不在這個 guild 的快取
        assert get(client)["unassigned"] == []
        assert client.repo.get_ticket_channel(T1) is not None


# ====== starlib.tickets ======


# ====== repository（真實 PostgreSQL） ======


class TestLobbyWriteRepository:
    """P-02 的大廳寫入：真實 PostgreSQL"""

    VALUES = dict(
        channel_id=LOBBY_A,
        guild_id=GUILD_ID,
        message_id=MESSAGE_A,
        category_id=5,
        ticket_category_id=CATEGORY_A,
        name_prefix="report",
        one_per_user=False,
        max_open=3,
        content_json='{"content": "hi"}',
        button_label="開單",
        button_emoji="🎫",
    )

    def test_insert_rejects_active_lobby_and_writes_nothing(self, repo):
        add_lobby(repo, name_prefix="old")
        assert not repo.insert_ticket_lobby(dict(self.VALUES), [10])
        snap = repo.get_ticket_lobby_snapshot(LOBBY_A)
        assert snap["name_prefix"] == "old"
        assert snap["manager_role_ids"] == []

    def test_update_if_conflict_writes_nothing(self, repo):
        add_lobby(repo, name_prefix="changed")
        repo.set_lobby_manager_roles(LOBBY_A, [10])
        assert not repo.update_ticket_lobby_if(LOBBY_A, {"name_prefix": "old"}, {"name_prefix": "new"}, [20])
        snap = repo.get_ticket_lobby_snapshot(LOBBY_A)
        assert (snap["name_prefix"], snap["manager_role_ids"]) == ("changed", [10])

    def test_remove_unassigns_only_its_tickets_in_the_same_transaction(self, repo):
        add_lobby(repo)
        add_ticket(repo, T1, LOBBY_A)
        add_ticket(repo, T2, LOBBY_B)
        assert repo.remove_ticket_lobby(LOBBY_A)
        assert repo.get_ticket_channel(T1).lobby_channel_id is None
        assert repo.get_ticket_channel(T2).lobby_channel_id == LOBBY_B

    def test_move_lobby_keeps_number_and_tickets(self, repo):
        add_lobby(repo, next_number=5, name_prefix="old")
        repo.set_lobby_manager_roles(LOBBY_A, [10])
        add_ticket(repo, T1, LOBBY_A)
        values = {k: v for k, v in self.VALUES.items() if k not in ("channel_id", "guild_id")}
        assert repo.move_ticket_lobby(LOBBY_A, LOBBY_B, values, [20])
        assert repo.get_ticket_lobby_snapshot(LOBBY_A) is None
        snap = repo.get_ticket_lobby_snapshot(LOBBY_B)
        assert (snap["name_prefix"], snap["next_number"], snap["manager_role_ids"]) == ("report", 5, [20])
        assert repo.get_ticket_channel(T1).lobby_channel_id == LOBBY_B
        assert repo.list_lobby_ticket_channels(LOBBY_A) == []
