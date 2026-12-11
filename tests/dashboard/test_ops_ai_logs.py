"""A-09：ops console 的對話紀錄頁後端（`starServer/dashboard/ops_ai_logs.py`）——瀏覽、篩選、刪除 bot 的回覆。

紀錄以 SQL 寫進 `ai_chat.ai_message_log`；`log` 與 `ops_ai_logs` 的 DB 換成 `repo`，測完 rollback。
假 bot 有自己的 event loop，`submit` 比照 `DiscordBot`；頻道的 `get_partial_message(...).delete` 由測試決定結果。
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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
GUILD = 950000000000000001
GUILD_GONE = 950000000000000002
CHANNEL = 950000000000000101
CHANNEL_GONE = 950000000000000102
USER = 950000000000000201
USER_UNKNOWN = 950000000000000202
ENTRY_KEYS = {
    "id",
    "at",
    "guild_id",
    "guild_name",
    "channel_id",
    "channel_name",
    "user_id",
    "user_name",
    "kind",
    "trigger_content",
    "reply_content",
    "reply_message_id",
    "outcome",
    "reply_deleted_at",
    "failure_kind",
    "sent_requests",
    "input_tokens",
    "output_tokens",
    "duration_ms",
    "config_version",
    "base_version",
    "tool_calls",
}


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


def http_error(cls, status: int):
    return cls(SimpleNamespace(status=status, reason="x"), "discord error")


def fake_channel(guild, channel_id: int, name: str):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.name = name
    ch.guild = guild
    ch.partials = {}

    def get_partial_message(mid):
        partial = ch.partials.get(mid)
        if partial is None:
            partial = MagicMock(spec=discord.PartialMessage)
            partial.id = mid
            partial.delete = AsyncMock()
            ch.partials[mid] = partial
        return partial

    ch.get_partial_message = MagicMock(side_effect=get_partial_message)
    return ch


def fake_guild(guild_id: int, name: str):
    g = MagicMock(spec=discord.Guild)
    g.id = guild_id
    g.name = name
    g.unavailable = False
    channel = fake_channel(g, CHANNEL, "general")
    channels = {CHANNEL: channel}
    g.get_channel = lambda cid: channels.get(cid)
    g.get_channel_or_thread = g.get_channel
    g.get_thread = lambda cid: None
    g.channel = channel
    return g


@pytest.fixture
def env(monkeypatch, repo):
    from starlib.ai_chat import log

    monkeypatch.setattr(log, "sqldb", repo, raising=False)
    try:
        ops_ai_logs = importlib.import_module("starServer.dashboard.ops_ai_logs")
    except ModuleNotFoundError:
        ops_ai_logs = None
    if ops_ai_logs is not None:
        monkeypatch.setattr(ops_ai_logs, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_message_log"))
    repo.session.flush()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    guild = fake_guild(GUILD, "測試伺服器")
    users = {USER: SimpleNamespace(id=USER, name="xiaoming", global_name="小明", display_name="小明")}
    state = SimpleNamespace(owners={int(USER_ID)}, guilds=[guild], guild=guild, users=users, ready=True)
    state.fetch_channel = AsyncMock(side_effect=http_error(discord.NotFound, 404))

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

        async def fetch_channel(self, channel_id):
            return await state.fetch_channel(channel_id)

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


def add_log(
    repo,
    *,
    guild_id: int = GUILD,
    channel_id: int = CHANNEL,
    user_id: int = USER,
    days_ago: float = 0,
    reply_message_id: int | None = 950000000000009001,
    deleted: bool = False,
) -> int:
    log_id = repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_message_log (at, guild_id, channel_id, kind, trigger_message_id, trigger_author_id, "
            "trigger_content, reply_message_id, reply_content, outcome, reply_deleted_at) "
            "VALUES (:at, :g, :c, 'reply', 950000000000008001, :u, '<@1> 你好', :rm, :rc, :outcome, :deleted) "
            "RETURNING id"
        ),
        {
            "at": nowtz() - timedelta(days=days_ago),
            "g": guild_id,
            "c": channel_id,
            "u": user_id,
            "rm": reply_message_id,
            "rc": "你好呀" if reply_message_id else None,
            "outcome": "replied" if reply_message_id else "limited",
            "deleted": nowtz() if deleted else None,
        },
    ).scalar_one()
    repo.session.flush()
    return log_id


def deleted_at(repo, log_id: int):
    return repo.session.execute(
        text("SELECT reply_deleted_at FROM ai_chat.ai_message_log WHERE id = :id"), {"id": log_id}
    ).scalar_one()


# ── 權限 ──────────────────────────────────────────────────


@pytest.mark.parametrize(("method", "path"), [("GET", f"{BASE}/logs"), ("DELETE", f"{BASE}/logs/1/reply")])
def test_non_owner_is_forbidden(repo, env, method, path):
    env.owners.clear()

    r = client_for(make_session(repo)).request(method, path)

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


def test_non_owner_delete_does_not_touch_discord(repo, env):
    log_id = add_log(repo)
    env.owners.clear()

    client_for(make_session(repo)).delete(f"{BASE}/logs/{log_id}/reply")

    assert env.guild.channel.get_partial_message.call_count == 0
    assert deleted_at(repo, log_id) is None


# ── 列表 ──────────────────────────────────────────────────


def test_list_entry_shape(owner, repo):
    log_id = add_log(repo)

    r = owner.get(f"{BASE}/logs")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_next"] is False
    [entry] = body["entries"]
    assert set(entry) == ENTRY_KEYS
    assert entry["id"] == str(log_id)
    assert (entry["guild_id"], entry["channel_id"], entry["user_id"]) == (str(GUILD), str(CHANNEL), str(USER))
    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == ("測試伺服器", "general", "小明")
    assert (entry["kind"], entry["outcome"]) == ("reply", "replied")
    assert (entry["trigger_content"], entry["reply_content"]) == ("<@1> 你好", "你好呀")
    assert entry["reply_message_id"] == "950000000000009001"
    assert entry["reply_deleted_at"] is None
    assert isinstance(entry["at"], str)


def test_list_entry_without_reply(owner, repo):
    add_log(repo, reply_message_id=None)

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert (entry["reply_message_id"], entry["reply_content"], entry["outcome"]) == (None, None, "limited")


def test_list_newest_first(owner, repo):
    older = add_log(repo, days_ago=1)
    newer = add_log(repo, days_ago=0)

    entries = owner.get(f"{BASE}/logs").json()["entries"]

    assert [e["id"] for e in entries] == [str(newer), str(older)]


def test_list_unknown_names_are_null(owner, repo):
    add_log(repo, guild_id=GUILD_GONE, channel_id=CHANNEL_GONE, user_id=USER_UNKNOWN)

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == (None, None, None)
    assert entry["guild_id"] == str(GUILD_GONE)


def test_list_bot_not_ready_still_lists_with_null_names(owner, repo, env):
    add_log(repo)
    env.ready = False

    r = owner.get(f"{BASE}/logs")

    assert r.status_code == 200, r.text
    [entry] = r.json()["entries"]
    assert (entry["guild_name"], entry["channel_name"], entry["user_name"]) == (None, None, None)


def test_list_filters_by_guild_and_user(owner, repo):
    both = add_log(repo)
    add_log(repo, guild_id=GUILD_GONE)
    add_log(repo, user_id=USER_UNKNOWN)

    by_guild = owner.get(f"{BASE}/logs", params={"guild_id": str(GUILD)}).json()["entries"]
    by_user = owner.get(f"{BASE}/logs", params={"user_id": str(USER)}).json()["entries"]
    by_both = owner.get(f"{BASE}/logs", params={"guild_id": str(GUILD), "user_id": str(USER)}).json()["entries"]

    assert {e["guild_id"] for e in by_guild} == {str(GUILD)} and len(by_guild) == 2
    assert {e["user_id"] for e in by_user} == {str(USER)} and len(by_user) == 2
    assert [e["id"] for e in by_both] == [str(both)]


def test_list_excludes_older_than_30_days(owner, repo):
    recent = add_log(repo, days_ago=29)
    add_log(repo, days_ago=31)

    entries = owner.get(f"{BASE}/logs").json()["entries"]

    assert [e["id"] for e in entries] == [str(recent)]


def test_list_pages_with_offset(owner, repo):
    from starlib.ai_chat import log

    size = log.PAGE_SIZE
    created = [add_log(repo, days_ago=(size - i) / 1000) for i in range(size + 1)]

    first = owner.get(f"{BASE}/logs").json()
    second = owner.get(f"{BASE}/logs", params={"offset": size}).json()

    assert len(first["entries"]) == size and first["has_next"] is True
    assert [e["id"] for e in second["entries"]] == [str(created[0])] and second["has_next"] is False


@pytest.mark.parametrize("param", ["guild_id", "user_id"])
@pytest.mark.parametrize("value", ["abc", "-1", "12.5"])
def test_list_bad_id_filter_is_400(owner, param, value):
    r = owner.get(f"{BASE}/logs", params={param: value})

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


# ── 刪除 bot 回覆 ─────────────────────────────────────────


def partial(env, message_id: int = 950000000000009001):
    return env.guild.channel.get_partial_message(message_id)


def test_delete_reply_deletes_discord_message_and_marks_deleted(owner, repo, env):
    log_id = add_log(repo)
    target = partial(env)
    env.guild.channel.get_partial_message.reset_mock()

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert r.status_code == 200, r.text
    env.guild.channel.get_partial_message.assert_called_once_with(950000000000009001)
    target.delete.assert_awaited_once()
    entry = r.json()
    assert set(entry) == ENTRY_KEYS
    assert entry["id"] == str(log_id)
    assert entry["reply_deleted_at"] is not None
    assert deleted_at(repo, log_id) is not None


def test_delete_shows_deleted_in_list(owner, repo):
    log_id = add_log(repo)

    owner.delete(f"{BASE}/logs/{log_id}/reply")

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]
    assert entry["reply_deleted_at"] is not None


def test_message_already_gone_counts_as_success(owner, repo, env):
    log_id = add_log(repo)
    partial(env).delete.side_effect = http_error(discord.NotFound, 404)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert r.status_code == 200, r.text
    assert deleted_at(repo, log_id) is not None


def test_channel_gone_counts_as_success(owner, repo, env):
    log_id = add_log(repo, channel_id=CHANNEL_GONE)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert r.status_code == 200, r.text
    assert deleted_at(repo, log_id) is not None


def test_bot_forbidden_is_403_and_log_unchanged(owner, repo, env):
    log_id = add_log(repo)
    partial(env).delete.side_effect = http_error(discord.Forbidden, 403)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (403, "bot_forbidden")
    assert deleted_at(repo, log_id) is None


def test_other_discord_error_is_502_and_log_unchanged(owner, repo, env):
    log_id = add_log(repo)
    partial(env).delete.side_effect = http_error(discord.HTTPException, 500)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (502, "delete_failed")
    assert deleted_at(repo, log_id) is None


def test_missing_log_is_404(owner):
    r = owner.delete(f"{BASE}/logs/{2**62}/reply")

    assert (r.status_code, r.json()["error"]) == (404, "log_not_found")


def test_expired_log_is_404_and_discord_untouched(owner, repo, env):
    log_id = add_log(repo, days_ago=31)
    target = partial(env)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (404, "log_not_found")
    target.delete.assert_not_awaited()


def test_log_without_reply_is_409(owner, repo):
    log_id = add_log(repo, reply_message_id=None)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (409, "no_reply")


def test_already_deleted_returns_200_without_calling_discord(owner, repo, env):
    log_id = add_log(repo, deleted=True)
    target = partial(env)

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert r.status_code == 200, r.text
    assert r.json()["reply_deleted_at"] is not None
    target.delete.assert_not_awaited()


def test_bot_not_ready_is_503_and_log_unchanged(owner, repo, env):
    log_id = add_log(repo)
    env.ready = False

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (503, "bot_unavailable")
    assert deleted_at(repo, log_id) is None
