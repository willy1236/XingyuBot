"""A-10：ops console 的可疑事件頁後端（`starServer/dashboard/ops_ai_events.py`）——列表與單筆完整內容。

事件以 SQL 寫進 `ai_chat.ai_safety_event`；`safety_events` 與 `ops_ai_events` 的 DB 換成 `repo`，測完 rollback。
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
from sqlalchemy import text

from starlib import sclient
from starlib import sqldb as real_sqldb
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/ai"
GUILD = 960000000000000001
CHANNEL = 960000000000000101
USER = 960000000000000201


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


def fake_guild(guild_id: int, name: str):
    g = MagicMock(spec=discord.Guild)
    g.id = guild_id
    g.name = name
    g.unavailable = False
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = CHANNEL
    ch.name = "general"
    ch.guild = g
    channels = {CHANNEL: ch}
    g.get_channel = lambda cid: channels.get(cid)
    g.get_channel_or_thread = g.get_channel
    g.get_thread = lambda cid: None
    return g


@pytest.fixture
def env(monkeypatch, repo):
    from starlib.ai_chat import safety_events

    monkeypatch.setattr(safety_events, "sqldb", repo, raising=False)
    try:
        ops_ai_events = importlib.import_module("starServer.dashboard.ops_ai_events")
    except ModuleNotFoundError:
        ops_ai_events = None
    if ops_ai_events is not None:
        monkeypatch.setattr(ops_ai_events, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_safety_event"))
    repo.session.flush()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    guild = fake_guild(GUILD, "測試伺服器")
    users = {USER: SimpleNamespace(id=USER, name="xiaoming", global_name="小明", display_name="小明")}
    state = SimpleNamespace(owners={int(USER_ID)}, guilds=[guild], users=users, ready=True)

    class FakeBot:
        guilds = state.guilds

        async def is_owner(self, user):
            return user.id in state.owners

        def is_ready(self):
            return state.ready

        def get_guild(self, guild_id):
            return next((g for g in state.guilds if g.id == guild_id), None)

        def get_user(self, user_id):
            return state.users.get(user_id)

        def get_channel(self, channel_id):
            for g in state.guilds:
                ch = g.get_channel(channel_id)
                if ch is not None:
                    return ch
            return None

        def submit(self, coro):
            return asyncio.run_coroutine_threadsafe(coro, loop)

    monkeypatch.setattr(sclient, "bot", FakeBot())
    yield state
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()
    real_sqldb.release_session()


# ── 權限 ──────────────────────────────────────────────────


@pytest.mark.parametrize("path", [f"{BASE}/events/1"])
def test_non_owner_is_forbidden(repo, env, path):
    env.owners.clear()

    r = client_for(make_session(repo)).get(path)

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


# ── 列表 ──────────────────────────────────────────────────


# ── 單筆 ──────────────────────────────────────────────────
