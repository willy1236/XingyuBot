"""A-17：ops console 的成員記憶頁後端（`starServer/dashboard/ops_ai_memory.py`）——查看、刪除任一成員的記憶。

    GET    /dashboard/ops/ai/memories?user_id=            200 {"disabled", "memories": [...]}，新到舊
    DELETE /dashboard/ops/ai/memories/{user_id}/{id}      204；不存在或不屬於該成員 404 memory_not_found
    DELETE /dashboard/ops/ai/memories/{user_id}           204；本來就沒有也 204

`starlib.ai_chat.memory` 的 DB 換成 `repo`，測完 rollback。假 bot 有自己的 event loop，`submit` 比照 `DiscordBot`。
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from starlib import sclient
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/ai/memories"
GUILD = 950000000000000001
GUILD_GONE = 950000000000000002
USER = 950000000000000301
OTHER = 950000000000000302
MEMORY_KEYS = {"id", "content", "source_guild_id", "source_guild_name", "created_at"}


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


@pytest.fixture
def env(monkeypatch, repo):
    from starlib.ai_chat import memory

    monkeypatch.setattr(memory, "sqldb", repo)
    try:
        module = importlib.import_module("starServer.dashboard.ops_ai_memory")
    except ModuleNotFoundError:
        module = None
    if module is not None:
        monkeypatch.setattr(module, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_memory"))
    repo.session.flush()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    state = SimpleNamespace(owners={int(USER_ID)}, ready=True)
    guilds = [SimpleNamespace(id=GUILD, name="測試伺服器", unavailable=False)]

    class FakeBot:
        def __init__(self):
            self.guilds = guilds

        async def is_owner(self, user):
            return user.id in state.owners

        def is_ready(self):
            return state.ready

        def get_guild(self, guild_id):
            return next((g for g in guilds if g.id == guild_id), None)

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


def add_memory(repo, content: str, *, user_id: int = USER, guild_id: int = GUILD, minutes_ago: float = 0) -> str:
    memory_id = repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_memory (user_id, content, source_guild_id, created_at) "
            "VALUES (:u, :c, :g, :at) RETURNING id"
        ),
        {"u": user_id, "c": content, "g": guild_id, "at": nowtz() - timedelta(minutes=minutes_ago)},
    ).scalar_one()
    repo.session.flush()
    return str(memory_id)


def remaining(repo, user_id: int = USER) -> set[str]:
    rows = repo.session.execute(text("SELECT content FROM ai_chat.ai_memory WHERE user_id = :u"), {"u": user_id})
    return {r.content for r in rows}


def listed(user_id: int = USER) -> list:
    """`/memory view` 查的就是 `list_for`。"""
    from starlib.ai_chat import memory

    return [r.content for r in memory.list_for(user_id)]


def get(client: TestClient, user_id: int | str = USER):
    return client.get(BASE, params={"user_id": str(user_id)})


# ── 權限與 ID ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", f"{BASE}?user_id={USER}"), ("DELETE", f"{BASE}/{USER}/{{id}}"), ("DELETE", f"{BASE}/{USER}")],
    ids=["list", "delete_one", "delete_all"],
)
def test_non_owner_is_forbidden(repo, env, method, path):
    memory_id = add_memory(repo, "我喜歡貓")
    env.owners.clear()

    r = client_for(make_session(repo)).request(method, path.format(id=memory_id))

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
    assert remaining(repo) == {"我喜歡貓"}


@pytest.mark.parametrize("bad", ["abc", "-1", "12.5"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", BASE + "?user_id={bad}"),
        ("DELETE", BASE + "/{bad}"),
        ("DELETE", BASE + "/{bad}/1"),
        ("DELETE", BASE + f"/{USER}/{{bad}}"),
    ],
    ids=["list", "delete_all", "delete_one_user", "delete_one_memory"],
)
def test_bad_id_is_400(owner, method, path, bad):
    r = owner.request(method, path.format(bad=bad))

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


def test_missing_user_id_is_400(owner):
    r = owner.get(BASE)

    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")


# ── 列表 ──────────────────────────────────────────────────


def test_list_shape_newest_first(owner, repo):
    older = add_memory(repo, "我喜歡貓", minutes_ago=10)
    newer = add_memory(repo, "我住台南", guild_id=GUILD_GONE)
    add_memory(repo, "別人的事", user_id=OTHER)

    r = get(owner)

    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"disabled", "memories"}
    assert body["disabled"] is False
    assert [m["id"] for m in body["memories"]] == [newer, older]
    first, second = body["memories"]
    assert set(first) == MEMORY_KEYS
    assert (first["content"], first["source_guild_id"], first["source_guild_name"]) == (
        "我住台南",
        str(GUILD_GONE),
        None,
    )
    assert (second["source_guild_id"], second["source_guild_name"]) == (str(GUILD), "測試伺服器")
    assert isinstance(first["created_at"], str) and "T" in first["created_at"]


def test_list_empty(owner):
    r = get(owner)

    assert (r.status_code, r.json()) == (200, {"disabled": False, "memories": []})


def test_list_shows_disabled(owner, repo):
    from starlib.ai_chat import memory

    add_memory(repo, "我喜歡貓")
    memory.set_disabled(USER, True)

    body = get(owner).json()

    assert body["disabled"] is True
    assert [m["content"] for m in body["memories"]] == ["我喜歡貓"]


def test_list_bot_not_ready_has_null_names(owner, repo, env):
    add_memory(repo, "我喜歡貓")
    env.ready = False

    r = get(owner)

    assert r.status_code == 200, r.text
    assert [m["source_guild_name"] for m in r.json()["memories"]] == [None]


def test_list_user_id_over_bigint_is_empty(owner):
    r = get(owner, 2**63)

    assert (r.status_code, r.json()) == (200, {"disabled": False, "memories": []})


# ── 刪除 ──────────────────────────────────────────────────


def test_delete_one(owner, repo):
    target = add_memory(repo, "刪掉")
    add_memory(repo, "留下")

    r = owner.delete(f"{BASE}/{USER}/{target}")

    assert (r.status_code, r.content) == (204, b"")
    assert listed() == ["留下"]


def test_delete_one_twice_is_404(owner, repo):
    target = add_memory(repo, "刪掉")
    owner.delete(f"{BASE}/{USER}/{target}")

    r = owner.delete(f"{BASE}/{USER}/{target}")

    assert (r.status_code, r.json()["error"]) == (404, "memory_not_found")


def test_delete_one_of_another_member_is_404(owner, repo):
    theirs = add_memory(repo, "別人的事", user_id=OTHER)

    r = owner.delete(f"{BASE}/{USER}/{theirs}")

    assert (r.status_code, r.json()["error"]) == (404, "memory_not_found")
    assert remaining(repo, OTHER) == {"別人的事"}


@pytest.mark.parametrize("path", [f"{USER}/{2**63}", f"{2**63}/1"], ids=["memory_id", "user_id"])
def test_delete_one_over_bigint_is_404(owner, path):
    r = owner.delete(f"{BASE}/{path}")

    assert (r.status_code, r.json()["error"]) == (404, "memory_not_found")


def test_delete_all(owner, repo):
    add_memory(repo, "一")
    add_memory(repo, "二")
    add_memory(repo, "別人的事", user_id=OTHER)

    r = owner.delete(f"{BASE}/{USER}")

    assert (r.status_code, r.content) == (204, b"")
    assert listed() == []
    assert remaining(repo, OTHER) == {"別人的事"}


@pytest.mark.parametrize("user_id", [USER, 2**63])
def test_delete_all_without_memories_is_204(owner, user_id):
    r = owner.delete(f"{BASE}/{user_id}")

    assert r.status_code == 204
