"""A-06：ops console 的 AI 用量頁後端（`starServer/dashboard/ops_ai_usage.py`）——用量統計與上限設定。

用量資料以 SQL 寫進 `ai_chat.ai_usage_daily`（卡上的資料設計）；`quota` 與 `ops_ai_usage` 的 DB 換成 `repo`，
測完 rollback，結束時用真的測試資料庫重新 `quota.load()`。
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from datetime import date, timedelta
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
GUILD_A = 940000000000000001
GUILD_B = 940000000000000002
USER_1 = 940000000000000101
USER_2 = 940000000000000102
DAY = date(2026, 11, 20)
CONFIG = {
    "daily_token_limit": 200000,
    "per_minute_limit": 6,
    "proactive_cooldown_seconds": 600,
    "daily_call_limit": 490,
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
    g.icon = None
    g.unavailable = False
    return g


@pytest.fixture
def env(monkeypatch, repo):
    from starlib.ai_chat import quota

    monkeypatch.setattr(quota, "sqldb", repo, raising=False)
    try:
        ops_ai_usage = importlib.import_module("starServer.dashboard.ops_ai_usage")
    except ModuleNotFoundError:
        ops_ai_usage = None
    if ops_ai_usage is not None:
        monkeypatch.setattr(ops_ai_usage, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_usage_daily"))
    repo.session.execute(text("DELETE FROM ai_chat.ai_runtime_config"))
    repo.session.flush()
    quota.load()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    guilds = [fake_guild(GUILD_A, "伺服器 A"), fake_guild(GUILD_B, "伺服器 B")]
    users = {USER_1: SimpleNamespace(id=USER_1, name="one", global_name="一號", display_name="一號")}
    state = SimpleNamespace(owners={int(USER_ID)}, guilds=guilds, users=users)

    class FakeBot:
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

    FakeBot.guilds = guilds
    monkeypatch.setattr(sclient, "bot", FakeBot())
    yield state
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()
    monkeypatch.undo()
    quota.load()
    real_sqldb.release_session()


@pytest.fixture
def owner(repo, env) -> TestClient:
    return client_for(make_session(repo))


def add_usage(repo, day: date, guild_id: int, user_id: int, calls: int, tokens: int, limited: int) -> None:
    repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_usage_daily (day, guild_id, user_id, calls, tokens, limited) "
            "VALUES (:day, :g, :u, :calls, :tokens, :limited)"
        ),
        {"day": day, "g": guild_id, "u": user_id, "calls": calls, "tokens": tokens, "limited": limited},
    )
    repo.session.flush()


def cfg_value(cfg, name: str):
    return cfg[name] if isinstance(cfg, dict) else getattr(cfg, name)


def by_id(entries: list[dict], key: str = "id") -> dict[str, dict]:
    return {e[key]: e for e in entries}


# ── 權限 ──────────────────────────────────────────────────

ENDPOINTS = [
    ("PUT", f"{BASE}/config", {**CONFIG, "per_minute_limit": 1}),
]


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS, ids=[f"{m} {p}" for m, p, _ in ENDPOINTS])
def test_non_owner_is_forbidden(repo, env, method, path, body):
    from starlib.ai_chat import quota

    env.owners.clear()
    r = client_for(make_session(repo)).request(method, path, json=body)

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
    assert cfg_value(quota.get_config(), "per_minute_limit") == 6


# ── 用量 ──────────────────────────────────────────────────


def test_usage_per_guild_for_day(owner, repo):
    from starlib.ai_chat import quota

    quota.set_config(**{**CONFIG, "daily_token_limit": 400})
    add_usage(repo, DAY, GUILD_A, USER_1, calls=3, tokens=300, limited=1)
    add_usage(repo, DAY, GUILD_A, USER_2, calls=1, tokens=100, limited=2)
    add_usage(repo, DAY, GUILD_B, 0, calls=2, tokens=50, limited=0)
    add_usage(repo, DAY - timedelta(days=1), GUILD_B, USER_1, calls=9, tokens=9999, limited=9)

    r = owner.get(f"{BASE}/usage", params={"day": DAY.isoformat()})

    assert r.status_code == 200, r.text
    guilds = by_id(r.json()["guilds"])
    a, b = guilds[str(GUILD_A)], guilds[str(GUILD_B)]
    assert (a["name"], a["calls"], a["tokens"], a["limited"], a["at_limit"]) == ("伺服器 A", 4, 400, 3, True)
    assert (b["name"], b["calls"], b["tokens"], b["limited"], b["at_limit"]) == ("伺服器 B", 2, 50, 0, False)


# ── 設定 ──────────────────────────────────────────────────


def test_put_config_takes_effect_immediately(owner):
    from starlib.ai_chat import quota

    wanted = {
        "daily_token_limit": 1000,
        "per_minute_limit": 1,
        "proactive_cooldown_seconds": 60,
        "daily_call_limit": 100,
    }

    r = owner.put(f"{BASE}/config", json=wanted)

    assert r.status_code in (200, 204), r.text
    body = owner.get(f"{BASE}/config").json()
    assert {k: body[k] for k in wanted} == wanted
    assert {k: cfg_value(quota.get_config(), k) for k in wanted} == wanted

    async def two_checks():
        return [quota.check(GUILD_A, USER_1), quota.check(GUILD_B, USER_1)]

    assert asyncio.run(two_checks()) == ["ok", "limited"]


def test_put_daily_call_limit_takes_effect_immediately(owner):
    from starlib.ai_chat import quota

    quota.record(GUILD_A, USER_1, 10, count_call=True)

    r = owner.put(f"{BASE}/config", json={**CONFIG, "daily_call_limit": 1})

    assert r.status_code in (200, 204), r.text

    async def checks():
        return [quota.check(GUILD_B, USER_2), quota.check_guild(GUILD_B)]

    assert asyncio.run(checks()) == ["limited", "limited"]


BAD_VALUES = [0, "abc"]


@pytest.mark.parametrize("value", BAD_VALUES, ids=[repr(v) for v in BAD_VALUES])
def test_put_config_rejects_non_positive_integer(owner, value):
    field = "daily_call_limit"
    r = owner.put(f"{BASE}/config", json={**CONFIG, "per_minute_limit": 3, field: value})

    assert (r.status_code, r.json().get("error")) == (400, "invalid_request"), r.text
    assert owner.get(f"{BASE}/config").json()["per_minute_limit"] == 6
