"""伺服器管理後台 P-02：新增、修改、移除私人頻道大廳（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starDiscord import ticket_lobby
from starlib import sclient
from starlib.database import TicketChannelLobby
from starlib.message_content import from_json
from starServer.dashboard import tickets
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_ROLES, g
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.tickets.lobby_helpers import (
    CATEGORY_OWN,
    CATEGORY_TICKET,
    LOBBY_A,
    LOBBY_NEW,
    OLD_MESSAGE,
    ROLE_1,
    ROLE_2,
    FakeBot,
    FakeChannel,
    FakeMessage,
)
from tests.tickets.lobby_helpers import FakeGuild as BaseGuild

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/tickets"
LOBBIES = f"{URL}/lobbies"
ACTOR_ID = int(USER_ID)
EVERYONE = 8_800_000_000_000_060
ROLE_MANAGED = 8_800_000_000_000_061
EMOJI_OK = "<:ok:700000000000001>"
EMOJI_GONE = "<:gone:700000000000002>"
ALL_PERMS = dict(
    manage_channels=True,
    manage_roles=True,
    manage_messages=True,
    view_channel=True,
    read_message_history=True,
    send_messages=True,
    embed_links=True,
)


class FakeRole:
    def __init__(self, rid: int, name: str, position: int, managed: bool = False):
        self.id = rid
        self.name = name
        self.position = position
        self.managed = managed
        self.color = SimpleNamespace(value=0)

    def is_default(self) -> bool:
        return self.id == EVERYONE


class Channel(FakeChannel):
    """帶名稱、位置與 bot 權限的頻道"""

    def __init__(self, cid, name="頻道", kind=discord.ChannelType.text, category_id=CATEGORY_OWN, **perms):
        super().__init__(cid, kind=kind, category_id=category_id)
        self.name = name
        self.position = 0
        self.category = SimpleNamespace(position=0, name="分類") if kind == discord.ChannelType.text else None
        self.perms = {**ALL_PERMS, **perms}

    def permissions_for(self, _member):
        return SimpleNamespace(**self.perms)


class FakeGuild(BaseGuild):
    def __init__(self):
        super().__init__()
        self.id = GUILD_ID
        self.unavailable = False
        self.lobby = Channel(LOBBY_A, "開單")
        self.ticket_category = Channel(CATEGORY_TICKET, "客服", kind=discord.ChannelType.category)
        self.channels = {self.lobby.id: self.lobby, self.ticket_category.id: self.ticket_category}
        self.roles_map = {
            EVERYONE: FakeRole(EVERYONE, "@everyone", 0),
            ROLE_1: FakeRole(ROLE_1, "客服人員", 5),
            ROLE_2: FakeRole(ROLE_2, "管理組", 6),
            ROLE_MANAGED: FakeRole(ROLE_MANAGED, "整合", 2, managed=True),
        }
        self.roles = list(self.roles_map.values())  # pyright: ignore[reportIncompatibleVariableOverride]
        self.actor = SimpleNamespace(id=ACTOR_ID, display_name="管理員", name="admin")
        self.emojis = [SimpleNamespace(id=700000000000001, name="ok", animated=False, __str__=lambda self: EMOJI_OK)]

    @property
    def text_channels(self):
        return [c for c in self.channels.values() if c.type == discord.ChannelType.text]

    @property
    def categories(self):
        return [c for c in self.channels.values() if c.type == discord.ChannelType.category]

    def get_role(self, rid):
        return self.roles_map.get(rid)

    def get_member(self, uid):
        return self.actor if uid == ACTOR_ID else None

    def get_emoji(self, eid):
        return SimpleNamespace(id=eid) if any(e.id == eid for e in self.emojis) else None

    async def create_text_channel(self, name, **kwargs):
        c = Channel(LOBBY_NEW, name)
        self.channels[c.id] = c
        self.created.append((name, kwargs))
        return c


class WebBot(FakeBot):
    def __init__(self, guild):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        super().__init__()
        pool = ThreadPoolExecutor(max_workers=1)
        self._guild = guild
        self.is_ready = lambda: True
        self.submit = lambda coro: pool.submit(asyncio.run, coro)

    def get_guild(self, gid):
        return self._guild if gid == GUILD_ID else None


@pytest.fixture
def client(discord_env, dashboard_env, repo, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
    monkeypatch.setattr(tickets, "sqldb", repo)
    monkeypatch.setattr(ticket_lobby, "sqldb", repo)
    guild = FakeGuild()
    bot = WebBot(guild)
    monkeypatch.setattr(sclient, "bot", bot)
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False, headers={"Origin": FRONTEND})
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.guild = guild  # pyright: ignore[reportAttributeAccessIssue]
    c.bot = bot  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    return c


def message(text: str = "請按按鈕") -> dict:
    return {"content": None, "embed": {"description": text}}


def body(**kw) -> dict:
    base = {
        "lobby_channel": {"kind": "existing", "id": str(LOBBY_A)},
        "ticket_category_id": str(CATEGORY_TICKET),
        "manager_role_ids": [str(ROLE_1)],
        "name_prefix": "Report Case",
        "one_per_user": True,
        "max_open": None,
        "message": message(),
        "button_label": "開單",
        "button_emoji": None,
    }
    base.update(kw)
    return base


def fields(r) -> set[str]:
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_request"
    return {f["path"] for f in r.json()["fields"]}


def add_lobby(client, **kw):
    """已存在的大廳與它的訊息，管理身分組 ROLE_1"""
    client.guild.lobby.messages[OLD_MESSAGE] = FakeMessage(OLD_MESSAGE)
    client.repo.merge(
        TicketChannelLobby(
            channel_id=LOBBY_A,
            category_id=1,
            guild_id=GUILD_ID,
            message_id=OLD_MESSAGE,
            ticket_category_id=CATEGORY_TICKET,
            name_prefix="old",
            **kw,
        )
    )
    client.repo.set_lobby_manager_roles(LOBBY_A, [ROLE_1])
    return client.guild.lobby.messages[OLD_MESSAGE]


class TestAccess:
    def test_manage_roles_only_is_forbidden(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_ROLES)]
        assert client.post(LOBBIES, json=body()).status_code == 403
        assert client.get(f"{URL}/options").status_code == 403
        assert client.put(f"{LOBBIES}/{LOBBY_A}", json={}).status_code == 403
        assert client.request("DELETE", f"{LOBBIES}/{LOBBY_A}", json={}).status_code == 403

    def test_no_session(self, client):
        client.cookies.clear()
        assert client.post(LOBBIES, json=body()).status_code == 401


class TestGetLobby:
    def test_other_guild_is_not_found(self, client):
        client.repo.merge(TicketChannelLobby(channel_id=LOBBY_A, category_id=1, guild_id=GUILD_ID + 1, message_id=1))
        assert client.get(f"{LOBBIES}/{LOBBY_A}").status_code == 404


class TestCreate:
    def test_creates_lobby_with_normalized_prefix(self, client):
        r = client.post(LOBBIES, json=body())
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["channel_id"] == str(LOBBY_A)
        assert data["failures"] == []
        snap = client.repo.get_ticket_lobby_snapshot(LOBBY_A)
        assert (snap["name_prefix"], snap["manager_role_ids"], snap["button_label"]) == (
            "report-case",
            [ROLE_1],
            "開單",
        )
        assert from_json(snap["content_json"]).embed.description == "請按按鈕"
        [(sent, kwargs)] = client.guild.lobby.sent
        assert kwargs["view"].children[0].custom_id == f"create_ticket_{LOBBY_A}"
        assert client.bot.views[0][0] == sent.id

    def test_same_channel_cannot_be_two_lobbies(self, client):
        assert client.post(LOBBIES, json=body()).status_code == 200
        assert fields(client.post(LOBBIES, json=body())) == {"lobby_channel"}
        assert len(client.guild.lobby.sent) == 1

    def test_validation_errors(self, client):
        r = client.post(
            LOBBIES,
            json=body(
                ticket_category_id=str(LOBBY_A),  # 不是分類
                manager_role_ids=[str(EVERYONE), str(ROLE_MANAGED), "999", str(ROLE_1), str(ROLE_1), "abc"],
                max_open=0,
                button_label="x" * 81,
                button_emoji=EMOJI_GONE,
            ),
        )
        assert fields(r) == {
            "ticket_category_id",
            "manager_role_ids.0",
            "manager_role_ids.1",
            "manager_role_ids.2",
            "manager_role_ids.4",
            "manager_role_ids.5",
            "max_open",
            "button_label",
            "button_emoji",
        }

    def test_unavailable_changes_nothing(self, client):
        client.guild.unavailable = True
        r = client.post(LOBBIES, json=body())
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert client.guild.lobby.sent == []
        assert client.repo.get_ticket_lobby_snapshot(LOBBY_A) is None


class TestUpdate:
    def put(self, client, original=None, **kw):
        if original is None:
            original = client.get(f"{LOBBIES}/{LOBBY_A}").json()["original"]
        return client.put(f"{LOBBIES}/{LOBBY_A}", json={**body(**kw), "original": original})

    def test_update_edits_message_and_saves(self, client):
        old = add_lobby(client)
        r = self.put(client, name_prefix="Support", max_open=3, manager_role_ids=[str(ROLE_1)])
        assert r.status_code == 200, r.text
        snap = client.repo.get_ticket_lobby_snapshot(LOBBY_A)
        assert (snap["name_prefix"], snap["max_open"], snap["message_id"]) == ("support", 3, OLD_MESSAGE)
        assert old.edits[0]["embeds"][0].description == "請按按鈕"

    def test_conflict_returns_latest_and_changes_nothing(self, client):
        old = add_lobby(client)
        original = client.get(f"{LOBBIES}/{LOBBY_A}").json()["original"]
        client.repo.update_ticket_lobby_if(LOBBY_A, {}, {"name_prefix": "someone-else"})
        r = self.put(client, original=original)
        assert r.status_code == 409
        data = r.json()
        assert (data["error"], data["deleted"]) == ("conflict", False)
        assert data["current"]["name_prefix"] == "someone-else"
        assert old.edits == []
        assert client.repo.get_ticket_lobby_snapshot(LOBBY_A)["name_prefix"] == "someone-else"
