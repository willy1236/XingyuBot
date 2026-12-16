"""伺服器管理後台 P-04：鎖定、重開、刪除私人頻道的端點（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starDiscord import ticket_channel, ticket_lobby
from starlib import sclient
from starlib.database import TicketChannel, TicketChannelLobby
from starServer.dashboard import tickets
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_ROLES, g
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.tickets.actions_helpers import (
    CONTROL,
    CREATED,
    CREATOR,
    LOBBY,
    ROLE_MANAGER,
    TICKET,
    FakeGuild,
    FakeMember,
    FakeTicketChannel,
    custom_ids,
    ticket_overwrites,
)
from tests.tickets.lobby_helpers import FakeBot

pytestmark = pytest.mark.usefixtures("dashboard_env")

CHANNELS = f"/dashboard/guilds/{GUILD_ID}/tickets/channels"
ACTOR_ID = int(USER_ID)


class Guild(FakeGuild):
    def __init__(self):
        super().__init__()
        self.id = GUILD_ID
        self.members[ACTOR_ID] = FakeMember(ACTOR_ID, manage_channels=True)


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
    for module in (tickets, ticket_lobby, ticket_channel):
        monkeypatch.setattr(module, "sqldb", repo)
    monkeypatch.setattr(ticket_channel, "_locks", {})
    monkeypatch.setattr(ticket_lobby, "_locks", {})
    guild = Guild()
    bot = WebBot(guild)
    monkeypatch.setattr(sclient, "bot", bot)
    repo.merge(
        TicketChannelLobby(channel_id=LOBBY, category_id=1, guild_id=GUILD_ID, message_id=1, ticket_category_id=1)
    )
    repo.set_lobby_manager_roles(LOBBY, [ROLE_MANAGER])
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False, headers={"Origin": FRONTEND})
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.guild = guild  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    return c


def add_ticket(client, *, closed=False, guild_id=GUILD_ID) -> FakeTicketChannel:
    client.repo.merge(
        TicketChannel(
            channel_id=TICKET,
            guild_id=guild_id,
            creator_id=CREATOR,
            created_at=CREATED,
            closed_at=CREATED if closed else None,
            closer_id=ACTOR_ID if closed else None,
            view_message_id=CONTROL,
            lobby_channel_id=LOBBY,
            locked_overwrites_json="{}" if closed else None,
        )
    )
    channel = FakeTicketChannel(client.guild, TICKET, ticket_overwrites())
    client.guild.channels[TICKET] = channel
    return channel


def snap(client):
    return client.repo.get_ticket_snapshot(TICKET)


class TestAccess:
    def test_manage_roles_only_is_forbidden(self, client):
        add_ticket(client)
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_ROLES)]
        assert client.post(f"{CHANNELS}/{TICKET}/lock").status_code == 403
        assert client.post(f"{CHANNELS}/{TICKET}/reopen").status_code == 403
        assert client.delete(f"{CHANNELS}/{TICKET}").status_code == 403
        assert snap(client)["closed_at"] is None

    @pytest.mark.parametrize(("method", "path"), [("POST", "/lock"), ("POST", "/reopen"), ("DELETE", "")])
    def test_unavailable_changes_nothing(self, client, method, path):
        channel = add_ticket(client)
        client.guild.unavailable = True
        r = client.request(method, f"{CHANNELS}/{TICKET}{path}")
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert channel.edits == [] and snap(client) is not None


class TestLock:
    def test_lock(self, client):
        channel = add_ticket(client)
        r = client.post(f"{CHANNELS}/{TICKET}/lock")
        assert r.status_code == 200, r.text
        assert r.json() == {"channel_id": str(TICKET), "status": "locked", "changed": True}
        s = snap(client)
        assert s["closed_at"] is not None and s["closer_id"] == ACTOR_ID
        assert channel.send_of(f"member:{CREATOR}") is False
        assert "透過後台" in channel.edits[0][1]
        assert custom_ids(channel.messages[CONTROL].edits[0]["view"])[0].startswith("ticket_reopen_")

    def test_other_guild_ticket_is_not_found(self, client):
        add_ticket(client, guild_id=GUILD_ID + 1)
        assert client.post(f"{CHANNELS}/{TICKET}/lock").status_code == 404

    def test_actor_not_in_guild(self, client):
        add_ticket(client)
        client.guild.members.pop(ACTOR_ID)
        assert client.post(f"{CHANNELS}/{TICKET}/lock").status_code == 403
