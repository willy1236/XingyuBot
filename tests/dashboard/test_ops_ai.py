"""A-03：ops console 的 AI 分頁後端——伺服器開關、頻道開關、封鎖（`starServer/dashboard/ops_ai.py`）。

假 bot 有自己的 event loop，`submit` 比照 `DiscordBot` 交給那個 loop；`access` 的 DB 換成 `repo`，測完 rollback，
結束時用真的測試資料庫重新 `load()`，讓記憶體回到與 DB 一致。
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib import sqldb as real_sqldb
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/ai"
GUILD_ID = 930000000000000001
CHANNEL_ID = 930000000000000101
OTHER_CHANNEL_ID = 930000000000000102
USER_A = 930000000000000201


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


def fake_text_channel(guild, channel_id: int, name: str):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.name = name
    ch.guild = guild
    ch.type = discord.ChannelType.text
    ch.position = channel_id % 100
    ch.category = None
    ch.permissions_for = MagicMock(return_value=discord.Permissions.all())
    return ch


def fake_guild(guild_id: int, name: str):
    g = MagicMock(spec=discord.Guild)
    g.id = guild_id
    g.name = name
    g.icon = None
    g.unavailable = False
    g.me = MagicMock(spec=discord.Member)
    g.text_channels = [
        fake_text_channel(g, CHANNEL_ID, "general"),
        fake_text_channel(g, OTHER_CHANNEL_ID, "chat"),
    ]
    g.channels = list(g.text_channels)
    by_id = {c.id: c for c in g.text_channels}
    g.get_channel = lambda cid: by_id.get(cid)
    g.get_channel_or_thread = g.get_channel
    return g


@pytest.fixture
def env(monkeypatch, repo):
    from starlib.ai_chat import access

    monkeypatch.setattr(access, "sqldb", repo)
    try:
        ops_ai = importlib.import_module("starServer.dashboard.ops_ai")
    except ModuleNotFoundError:
        ops_ai = None
    if ops_ai is not None:
        monkeypatch.setattr(ops_ai, "sqldb", repo, raising=False)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    guild = fake_guild(GUILD_ID, "測試伺服器")
    state = SimpleNamespace(owners={int(USER_ID)}, guilds=[guild], guild=guild, users={})

    class FakeBot:
        guilds = state.guilds

        async def is_owner(self, user):
            return user.id in state.owners

        def is_ready(self):
            return True

        def get_guild(self, guild_id):
            return next((g for g in state.guilds if g.id == guild_id), None)

        def get_user(self, user_id):
            return state.users.get(user_id)

        def submit(self, coro):
            return asyncio.run_coroutine_threadsafe(coro, loop)

    monkeypatch.setattr(sclient, "bot", FakeBot())
    yield state
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()
    monkeypatch.undo()
    access.load()
    real_sqldb.release_session()


@pytest.fixture
def owner(repo, env) -> TestClient:
    return client_for(make_session(repo))


def guild_entry(body, guild_id: int) -> dict:
    entries = [g for g in body["guilds"] if g["id"] == str(guild_id)]
    assert len(entries) == 1, body
    return entries[0]


# ── 權限與輸入格式 ────────────────────────────────────────

ENDPOINTS = [
    ("PUT", f"{BASE}/guilds/{GUILD_ID}", {"enabled": True}),
    ("PUT", f"{BASE}/blocks/{USER_A}", {"note": "洗版"}),
]


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS, ids=[f"{m} {p}" for m, p, _ in ENDPOINTS])
def test_non_owner_is_forbidden(repo, env, method, path, body):
    from starlib.ai_chat import access

    env.owners.clear()
    r = client_for(make_session(repo)).request(method, path, json=body)

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
    assert access.guild_enabled(GUILD_ID) is False
    assert access.channel_enabled(CHANNEL_ID) is True
    assert access.user_blocked(USER_A) is False


# ── 伺服器開關 ────────────────────────────────────────────


def test_enable_guild_takes_effect_without_restart(owner):
    from starlib.ai_chat import access

    r = owner.put(f"{BASE}/guilds/{GUILD_ID}", json={"enabled": True})

    assert r.status_code in (200, 204), r.text
    assert access.guild_enabled(GUILD_ID) is True
    assert guild_entry(owner.get(f"{BASE}/guilds").json(), GUILD_ID)["enabled"] is True

    r = owner.put(f"{BASE}/guilds/{GUILD_ID}", json={"enabled": False})

    assert r.status_code in (200, 204), r.text
    assert access.guild_enabled(GUILD_ID) is False
    assert guild_entry(owner.get(f"{BASE}/guilds").json(), GUILD_ID)["enabled"] is False


# ── 頻道開關 ──────────────────────────────────────────────


# ── 封鎖 ──────────────────────────────────────────────────


def test_block_list_and_unblock(owner, env):
    from starlib.ai_chat import access

    env.users[USER_A] = SimpleNamespace(id=USER_A, name="badguy", global_name="壞人", display_name="壞人")

    r = owner.put(f"{BASE}/blocks/{USER_A}", json={"note": "洗版"})

    assert r.status_code in (200, 204), r.text
    assert access.user_blocked(USER_A) is True
    blocks = owner.get(f"{BASE}/blocks").json()["blocks"]
    entry = next(b for b in blocks if b["user_id"] == str(USER_A))
    assert entry["note"] == "洗版"
    assert entry["name"] in ("壞人", "badguy")
    assert entry["blocked_at"]

    r = owner.delete(f"{BASE}/blocks/{USER_A}")

    assert r.status_code in (200, 204), r.text
    assert access.user_blocked(USER_A) is False
    assert all(b["user_id"] != str(USER_A) for b in owner.get(f"{BASE}/blocks").json()["blocks"])
