"""A-10：ops console 的可疑事件頁後端（`starServer/dashboard/ops_ai_events.py`）——列表與單筆完整內容。

事件以 SQL 寫進 `ai_chat.ai_safety_event`；`safety_events` 與 `ops_ai_events` 的 DB 換成 `repo`，測完 rollback。
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from starlib import sclient
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/ai"
GUILD = 960000000000000001
GUILD_GONE = 960000000000000002
CHANNEL = 960000000000000101
CHANNEL_GONE = 960000000000000102
USER = 960000000000000201
USER_UNKNOWN = 960000000000000202
TRIGGER = 960000000000000301
DETAIL = "Content filter triggered. Finish reason: 'SAFETY'"
CONTEXT = "[小明 (960000000000000201)] 【觸發訊息】危險的話"
LIST_KEYS = {
    "id",
    "at",
    "kind",
    "guild_id",
    "guild_name",
    "channel_id",
    "channel_name",
    "user_id",
    "user_name",
    "trigger_message_id",
    "message_url",
    "reason",
}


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


@pytest.fixture
def owner(repo, env) -> TestClient:
    return client_for(make_session(repo))


def add_event(
    repo,
    *,
    guild_id: int = GUILD,
    channel_id: int = CHANNEL,
    user_id: int | None = USER,
    kind: str = "reply",
    days_ago: float = 0,
    detail: str = DETAIL,
) -> int:
    event_id = repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_safety_event (at, guild_id, channel_id, user_id, kind, trigger_message_id, "
            "context, detail) VALUES (:at, :g, :c, :u, :kind, :tm, :context, :detail) RETURNING id"
        ),
        {
            "at": nowtz() - timedelta(days=days_ago),
            "g": guild_id,
            "c": channel_id,
            "u": user_id,
            "kind": kind,
            "tm": TRIGGER,
            "context": CONTEXT,
            "detail": detail,
        },
    ).scalar_one()
    repo.session.flush()
    return event_id


# ── 權限 ──────────────────────────────────────────────────


@pytest.mark.parametrize("path", [f"{BASE}/events", f"{BASE}/events/1"])
def test_non_owner_is_forbidden(repo, env, path):
    env.owners.clear()

    r = client_for(make_session(repo)).get(path)

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


# ── 列表 ──────────────────────────────────────────────────


def test_list_entry_shape(owner, repo):
    event_id = add_event(repo)

    r = owner.get(f"{BASE}/events")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_next"] is False
    [entry] = body["entries"]
    assert set(entry) == LIST_KEYS, "列表不含 context、detail"
    assert entry["id"] == str(event_id)
    assert (entry["guild_id"], entry["channel_id"], entry["user_id"]) == (str(GUILD), str(CHANNEL), str(USER))
    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == ("測試伺服器", "general", "小明")
    assert entry["kind"] == "reply"
    assert entry["trigger_message_id"] == str(TRIGGER)
    assert entry["message_url"] == f"https://discord.com/channels/{GUILD}/{CHANNEL}/{TRIGGER}"
    assert entry["reason"] == "SAFETY"
    assert isinstance(entry["at"], str)


def test_list_reason_null_when_unparseable(owner, repo):
    add_event(repo, detail="something unexpected")

    [entry] = owner.get(f"{BASE}/events").json()["entries"]

    assert entry["reason"] is None


def test_list_proactive_event_has_null_user(owner, repo):
    add_event(repo, user_id=None, kind="proactive")

    [entry] = owner.get(f"{BASE}/events").json()["entries"]

    assert (entry["kind"], entry["user_id"], entry["user_name"]) == ("proactive", None, None)


def test_list_unknown_names_are_null(owner, repo):
    add_event(repo, guild_id=GUILD_GONE, channel_id=CHANNEL_GONE, user_id=USER_UNKNOWN)

    [entry] = owner.get(f"{BASE}/events").json()["entries"]

    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == (None, None, None)


def test_list_bot_not_ready_still_lists_with_null_names(owner, repo, env):
    add_event(repo)
    env.ready = False

    r = owner.get(f"{BASE}/events")

    assert r.status_code == 200, r.text
    [entry] = r.json()["entries"]
    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == (None, None, None)


def test_list_newest_first_and_excludes_older_than_30_days(owner, repo):
    older = add_event(repo, days_ago=2)
    newer = add_event(repo, days_ago=1)
    add_event(repo, days_ago=31)

    entries = owner.get(f"{BASE}/events").json()["entries"]

    assert [e["id"] for e in entries] == [str(newer), str(older)]


def test_list_pages_with_offset(owner, repo):
    from starlib.ai_chat import safety_events

    size = safety_events.PAGE_SIZE
    created = [add_event(repo, days_ago=(size - i) / 1000) for i in range(size + 1)]

    first = owner.get(f"{BASE}/events").json()
    second = owner.get(f"{BASE}/events", params={"offset": size}).json()

    assert len(first["entries"]) == size and first["has_next"] is True
    assert [e["id"] for e in second["entries"]] == [str(created[0])] and second["has_next"] is False


# ── 單筆 ──────────────────────────────────────────────────


def test_get_event_has_context_and_detail(owner, repo):
    event_id = add_event(repo)

    r = owner.get(f"{BASE}/events/{event_id}")

    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == LIST_KEYS | {"context", "detail"}
    assert body["id"] == str(event_id)
    assert (body["context"], body["detail"]) == (CONTEXT, DETAIL)
    assert body["message_url"] == f"https://discord.com/channels/{GUILD}/{CHANNEL}/{TRIGGER}"


@pytest.mark.parametrize("event_id", [str(2**62), str(2**63), str(2**64 - 1)], ids=["missing", "over_bigint", "max"])
def test_get_missing_is_404(owner, event_id):
    r = owner.get(f"{BASE}/events/{event_id}")

    assert (r.status_code, r.json()["error"]) == (404, "event_not_found")


def test_get_older_than_30_days_is_404(owner, repo):
    event_id = add_event(repo, days_ago=31)

    r = owner.get(f"{BASE}/events/{event_id}")

    assert (r.status_code, r.json()["error"]) == (404, "event_not_found")


@pytest.mark.parametrize("event_id", ["abc", "0", "1.5"])
def test_get_bad_id_is_400(owner, event_id):
    r = owner.get(f"{BASE}/events/{event_id}")

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")
