"""ops console AI 端點的前後端契約：回應欄位要等於 domalyze_frontend 的型別（`lib/dashboard-ops-ai*.ts`），
寫入後 bot 讀的記憶體要與 DB 一致。

改欄位時兩邊一起改。`quota`、`log`、`safety_events`、`memory` 換成 `repo`，測完 rollback。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from starlib import sclient
from starlib.ai_chat import access, log, memory, quota, safety_events
from starlib.database import AIMemory, AIMessageLog, AISafetyEvent, AIUsageDaily
from starlib.utils import nowtz
from starServer.dashboard import ops_ai_events, ops_ai_logs
from tests.dashboard.test_ops_ai_edges import BASE, GUILD, TEXT, USER, bot, owner  # noqa: F401  pytest fixtures

pytestmark = pytest.mark.usefixtures("dashboard_env")

AI_GUILD = {"id", "name", "icon_url", "enabled", "disabled_channels"}
AI_CHANNEL = {"id", "name", "type", "enabled"}
AI_BLOCK = {"user_id", "name", "note", "blocked_at"}
AI_RUNTIME_CONFIG = {"daily_token_limit", "per_minute_limit", "proactive_cooldown_seconds", "daily_call_limit"}
AI_USAGE = {"day", "key_usage", "guilds"}
AI_KEY_USAGE = {"day", "calls", "limit"}
AI_GUILD_USAGE = {"id", "name", "calls", "tokens", "limited", "at_limit"}
AI_MEMBER_USAGE = {"user_id", "name", "calls", "tokens", "limited"}
AI_LOG_ENTRY = {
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
AI_SAFETY_EVENT = {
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
AI_SAFETY_EVENT_DETAIL = AI_SAFETY_EVENT | {"context", "detail"}
AI_MEMORY = {"id", "content", "source_guild_id", "source_guild_name", "created_at"}


@pytest.fixture
def seeded(repo, bot, monkeypatch):  # noqa: F811
    """每個清單端點各有一筆資料。"""
    for module in (quota, log, safety_events, memory, ops_ai_logs, ops_ai_events):
        monkeypatch.setattr(module, "sqldb", repo, raising=False)
    # edges 的假 bot 只有開關端點用到的部分
    monkeypatch.setattr(sclient.bot, "get_channel", lambda cid: None, raising=False)
    user = SimpleNamespace(name="xiaoming", global_name="小明", display_name="小明")
    monkeypatch.setattr(sclient.bot, "get_user", lambda uid: user)
    at = nowtz()
    log_row = AIMessageLog(
        at=at,
        guild_id=GUILD,
        channel_id=TEXT,
        kind="reply",
        trigger_message_id=1,
        trigger_author_id=USER,
        trigger_content="嗨",
        outcome="replied",
    )
    event = AISafetyEvent(
        at=at,
        kind="reply",
        guild_id=GUILD,
        channel_id=TEXT,
        user_id=USER,
        trigger_message_id=1,
        context="ctx",
        detail="Content filter triggered. Finish reason: 'SAFETY'",
    )
    repo.session.add_all(
        [
            log_row,
            event,
            AIUsageDaily(day=at.date(), guild_id=GUILD, user_id=USER, calls=1, tokens=10, limited=0),
            AIMemory(user_id=USER, content="喜歡貓", source_guild_id=GUILD, created_at=at),
        ]
    )
    repo.session.flush()
    quota.load()
    yield event
    monkeypatch.undo()
    quota.load()


def test_switch_and_block_responses(owner):  # noqa: F811
    guild = owner.put(f"{BASE}/guilds/{GUILD}", json={"enabled": True}).json()
    assert set(guild) == AI_GUILD
    assert set(owner.put(f"{BASE}/guilds/{GUILD}/channels/{TEXT}", json={"enabled": False}).json()) == AI_CHANNEL
    assert set(owner.put(f"{BASE}/blocks/{USER}", json={}).json()) == AI_BLOCK

    guilds = owner.get(f"{BASE}/guilds").json()
    assert set(guilds) == {"guilds"}
    assert all(set(g) == AI_GUILD for g in guilds["guilds"])
    disabled = [c for g in guilds["guilds"] for c in g["disabled_channels"]]
    assert disabled and all(set(c) == {"id", "name"} for c in disabled)
    channels = owner.get(f"{BASE}/guilds/{GUILD}/channels").json()
    assert set(channels) == {"channels"} and all(set(c) == AI_CHANNEL for c in channels["channels"])
    blocks = owner.get(f"{BASE}/blocks").json()
    assert set(blocks) == {"blocks"} and [set(b) for b in blocks["blocks"]] == [AI_BLOCK]


def test_usage_and_config_responses(owner, seeded):  # noqa: F811
    usage = owner.get(f"{BASE}/usage").json()
    assert set(usage) == AI_USAGE
    assert set(usage["key_usage"]) == AI_KEY_USAGE
    assert [set(g) for g in usage["guilds"]] == [AI_GUILD_USAGE]
    members = owner.get(f"{BASE}/usage/{GUILD}/members").json()
    assert set(members) == {"day", "members"} and [set(m) for m in members["members"]] == [AI_MEMBER_USAGE]

    config = owner.get(f"{BASE}/config").json()
    assert set(config) == AI_RUNTIME_CONFIG
    assert set(owner.put(f"{BASE}/config", json=config).json()) == AI_RUNTIME_CONFIG


def test_log_event_and_memory_responses(owner, seeded):  # noqa: F811
    logs = owner.get(f"{BASE}/logs", params={"guild_id": str(GUILD)}).json()
    assert set(logs) == {"entries", "has_next"}
    assert [set(e) for e in logs["entries"]] == [AI_LOG_ENTRY]

    events = owner.get(f"{BASE}/events").json()
    assert set(events) == {"entries", "has_next"}
    assert all(set(e) == AI_SAFETY_EVENT for e in events["entries"]) and events["entries"]
    assert set(owner.get(f"{BASE}/events/{seeded.id}").json()) == AI_SAFETY_EVENT_DETAIL

    memories = owner.get(f"{BASE}/memories", params={"user_id": str(USER)}).json()
    assert set(memories) == {"disabled", "memories"}
    assert [set(m) for m in memories["memories"]] == [AI_MEMORY]


@pytest.mark.parametrize("on", [True, False], ids=["set", "clear"])
def test_writes_leave_memory_matching_db(owner, on):  # noqa: F811
    """端點回應後，bot 讀到的狀態就是重啟後從 DB 讀到的狀態。"""

    def state() -> tuple[bool, bool, bool]:
        return access.guild_enabled(GUILD), access.channel_enabled(TEXT), access.user_blocked(USER)

    def write(flag: bool) -> None:
        owner.put(f"{BASE}/guilds/{GUILD}", json={"enabled": flag})
        owner.put(f"{BASE}/guilds/{GUILD}/channels/{TEXT}", json={"enabled": not flag})
        owner.request("PUT" if flag else "DELETE", f"{BASE}/blocks/{USER}", json={})

    write(True)
    if not on:
        write(False)
    served = state()

    access.load()

    assert served == state() == (on, not on, on)
