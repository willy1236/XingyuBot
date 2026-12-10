"""話題分析與設定版本端點的回應欄位，對照前端 `lib/dashboard-ops-ai-topics.ts` 的型別與契約 fixture。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from starlib import sclient
from starlib.ai_chat import config_version, topics
from starlib.utils import nowtz
from starServer.dashboard import ops_ai_logs, ops_ai_topics
from tests.ai_chat.fakes import next_id
from tests.ai_chat.topic_data import insert_log, insert_topic
from tests.dashboard.test_ops_ai_contract import AI_LOG_ENTRY
from tests.dashboard.test_ops_ai_edges import BASE, GUILD, TEXT, USER, bot, owner  # noqa: F401  pytest fixtures

pytestmark = pytest.mark.usefixtures("dashboard_env")

AI_TOPIC = {
    "id",
    "guild_id",
    "guild_name",
    "channel_id",
    "channel_name",
    "started_at",
    "ended_at",
    "row_count",
    "exchange_count",
    "config_version",
    "mixed_version",
    "analyzer_version",
    "status",
    "resolved",
    "corrected",
    "dissatisfied",
    "category",
    "summary",
    "analyzed_at",
}
AI_TOPIC_DETAIL = AI_TOPIC | {"entries", "expired_count"}
AI_TOPIC_STATS = {
    "total",
    "categories",
    "unresolved",
    "corrected",
    "dissatisfied",
    "skipped",
    "failed",
    "analyzer_versions",
}
AI_TOPIC_CATEGORIES = {"none", "tool", "persona", "knowledge", "other"}
AI_VERSION_GROUP = {"base_version", "first_seen_at", "topic_count", "versions"}
AI_VERSION = {"version", "first_seen_at", "topic_count"}
AI_VERSION_CONTENT = {"version", "base_version", "first_seen_at", "snapshot"}


@pytest.fixture
def seeded(repo, bot, monkeypatch):  # noqa: F811
    """一個版本、兩個話題（分析完成與待分析），完成的那個有一筆對話紀錄。回傳 (話題 ID, 版本)。"""
    for module in (topics, config_version, ops_ai_topics, ops_ai_logs):
        monkeypatch.setattr(module, "sqldb", repo, raising=False)
    # edges 的假 bot 只有開關端點用到的部分
    monkeypatch.setattr(sclient.bot, "get_channel", lambda cid: None, raising=False)
    monkeypatch.setattr(sclient.bot, "get_user", lambda uid: None, raising=False)
    version = config_version.register({"persona": f"契約 {next_id()}"}, None, False)
    at = nowtz() - timedelta(hours=1)
    session = repo.session
    topic_id = insert_topic(session, ended_at=at, guild_id=GUILD, channel_id=TEXT, config_version=version)
    insert_topic(session, ended_at=at, guild_id=GUILD, channel_id=TEXT, status="pending")
    insert_log(session, at=at, guild_id=GUILD, channel_id=TEXT, user_id=USER, topic_id=topic_id)
    session.flush()
    return topic_id, version


def test_topic_responses(owner, seeded):  # noqa: F811
    topic_id, _ = seeded

    listed = owner.get(f"{BASE}/topics", params={"guild_id": str(GUILD)}).json()
    assert set(listed) == {"entries", "has_next"}
    assert [set(e) for e in listed["entries"]] == [AI_TOPIC, AI_TOPIC]

    stats = owner.get(f"{BASE}/topics/stats", params={"guild_id": str(GUILD), "compare": "true"}).json()
    assert set(stats) == AI_TOPIC_STATS
    assert set(stats["categories"]) == AI_TOPIC_CATEGORIES

    detail = owner.get(f"{BASE}/topics/{topic_id}").json()
    assert set(detail) == AI_TOPIC_DETAIL
    assert [set(e) for e in detail["entries"]] == [AI_LOG_ENTRY]


def test_version_responses(owner, seeded):  # noqa: F811
    _, version = seeded

    groups = owner.get(f"{BASE}/versions").json()
    assert groups and all(set(g) == AI_VERSION_GROUP for g in groups)
    assert all(set(v) == AI_VERSION for g in groups for v in g["versions"])

    base_version = next(g["base_version"] for g in groups if version in {v["version"] for v in g["versions"]})
    for requested in (version, base_version):
        assert set(owner.get(f"{BASE}/versions/{requested}").json()) == AI_VERSION_CONTENT
