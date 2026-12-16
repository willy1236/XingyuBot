"""營運入口的 Discord ID 查詢與共通成員（假 bot；權限檢查走真實 PostgreSQL，測完 rollback）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = "/dashboard/ops/discord/lookup"
AT = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
ME = 999


def http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="x"), "x")


def fake_role(role_id: int, *, default: bool = False, color: int = 0x3498DB):
    return SimpleNamespace(
        id=role_id,
        name=f"role{role_id}",
        position=3,
        color=discord.Colour(color),
        permissions=discord.Permissions(2**40 + 8),
        is_default=lambda: default,
    )


def fake_guild(guild_id: int, *, members=None, roles=(), chunked: bool = True):
    members = members or {}
    roles = {r.id: r for r in roles}
    roles.setdefault(guild_id, fake_role(guild_id, default=True))
    return SimpleNamespace(
        id=guild_id,
        name=f"g{guild_id}",
        icon=None,
        owner_id=7,
        owner=None,
        member_count=12,
        text_channels=[1, 2],
        voice_channels=[3],
        verification_level=discord.VerificationLevel.medium,
        created_at=AT,
        chunked=chunked,
        members=list(members.values()),
        get_member=members.get,
        get_role=roles.get,
    )


def fake_message(message_id: int, *, content: str, author_id: int = 5, guild=None, mentions=()):
    return SimpleNamespace(
        id=message_id,
        guild=guild,
        author=SimpleNamespace(
            id=author_id, display_name="作者", display_avatar=SimpleNamespace(url="https://cdn/b.png")
        ),
        content=content,
        mentions=list(mentions),
        created_at=AT,
        jump_url="https://discord.com/channels/1/2/3",
        embeds=[discord.Embed(title="標題")],
        attachments=[],
    )


def fake_channel(channel_id: int, *, guild=None, messages=None, fetch_error=None, messageable: bool = True):
    attrs = dict(
        id=channel_id,
        name=f"c{channel_id}",
        type=discord.ChannelType.text,
        category=SimpleNamespace(id=50, name="類別"),
        guild=guild,
        created_at=AT,
    )
    if messageable:

        async def fetch_message(message_id: int):
            if fetch_error is not None:
                raise fetch_error
            if messages is None or message_id not in messages:
                raise http_error(discord.NotFound, 404)
            return messages[message_id]

        attrs["fetch_message"] = fetch_message
    return SimpleNamespace(**attrs)


@pytest.fixture
def world(monkeypatch):
    """假 bot 的快取；測試往裡面放東西。fetch_user 預設 404，可改成丟指定的例外。"""
    pool = ThreadPoolExecutor(max_workers=1)
    state = SimpleNamespace(
        ready=True,
        guilds=[],
        users={},
        fetched={},
        fetch_error=None,
        channels={},
        intents=discord.Intents.all(),
    )

    async def is_owner(user):
        return user.id == int(USER_ID)

    async def fetch_user(user_id: int):
        if state.fetch_error is not None:
            raise state.fetch_error
        if user_id in state.fetched:
            return state.fetched[user_id]
        raise http_error(discord.NotFound, 404)

    fake = SimpleNamespace(
        is_owner=is_owner,
        is_ready=lambda: state.ready,
        guilds=state.guilds,
        get_guild=lambda i: next((g for g in state.guilds if g.id == i), None),
        get_user=state.users.get,
        fetch_user=fetch_user,
        get_channel=state.channels.get,
        submit=lambda coro: pool.submit(asyncio.run, coro),
        user=SimpleNamespace(id=ME),
    )
    fake.intents = state.intents
    monkeypatch.setattr(sclient, "bot", fake)
    yield state
    pool.shutdown()


@pytest.fixture
def owner(repo, world) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", make_session(repo))
    c.headers["Origin"] = FRONTEND
    return c


def test_non_owner_is_forbidden(repo, world, monkeypatch):
    async def nobody(user):
        return False

    monkeypatch.setattr(sclient.bot, "is_owner", nobody)
    c = TestClient(make_app(), base_url="https://testserver")
    c.cookies.set("dashboard_session", make_session(repo))
    c.headers["Origin"] = FRONTEND
    r = c.get(URL, params={"id": "1"})
    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


@pytest.mark.parametrize(
    "params",
    [
        {"id": "abc"},
        {"id": "9" * 5000},
    ],
)
def test_invalid_id(owner, params):
    r = owner.get(URL, params=params)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


@pytest.mark.parametrize(("mentions", "author", "hidden"), [((), 5, True)])
def test_message_content_hidden_without_intent(owner, world, mentions, author, hidden):
    world.intents.message_content = False
    guild = fake_guild(10)
    msg = fake_message(40, content="", guild=guild, author_id=author, mentions=mentions)
    world.channels[20] = fake_channel(20, guild=guild, messages={40: msg})
    message = owner.get(URL, params={"id": "40", "channel_id": "20"}).json()["matches"][0]
    assert message["content_hidden"] is hidden


# ====== 共通成員 ======
