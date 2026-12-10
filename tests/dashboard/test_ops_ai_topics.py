"""A-22：`GET /dashboard/ops/ai/topics`（`starServer/dashboard/ops_ai_topics.py`）。

話題以 SQL 寫入；`topics` 與 `ops_ai_topics` 的 DB 換成 `repo`，測完 rollback。假 bot 同對話紀錄頁的測試。

不能自動測：「話題分析」頁的畫面與分頁籤（前端另一個 repo）。
"""

from __future__ import annotations

import importlib
from datetime import timedelta

import pytest
from sqlalchemy import text

from starlib.utils import nowtz
from tests.ai_chat.topic_data import insert_topic
from tests.dashboard.test_ops_ai_logs import (  # noqa: F401  pytest fixtures
    BASE,
    CHANNEL,
    CHANNEL_GONE,
    GUILD,
    GUILD_GONE,
    client_for,
    env,
    owner,
)
from tests.helpers.dashboard_auth import make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

TOPIC_KEYS = {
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


@pytest.fixture
def topics_db(monkeypatch, repo, env):
    for name in ("starlib.ai_chat.topics", "starServer.dashboard.ops_ai_topics"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(module, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_topic"))
    repo.session.flush()
    return repo


def add_topic(repo, *, days_ago: float = 0, guild_id: int = GUILD, channel_id: int = CHANNEL, **kwargs) -> int:
    topic_id = insert_topic(
        repo.session,
        ended_at=nowtz() - timedelta(days=days_ago),
        guild_id=guild_id,
        channel_id=channel_id,
        **kwargs,
    )
    repo.session.flush()
    return topic_id


def test_non_owner_is_forbidden(repo, env):
    env.owners.clear()

    r = client_for(make_session(repo)).get(f"{BASE}/topics")

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


def test_list_entry_shape(owner, topics_db):
    topic_id = add_topic(
        topics_db,
        row_count=3,
        resolved="no",
        corrected=True,
        category="tool",
        summary="查不到伺服器",
        config_version="aaaaaaaaaaaa",
        mixed=True,
    )

    r = owner.get(f"{BASE}/topics")

    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"entries", "has_next"} and body["has_next"] is False
    [entry] = body["entries"]
    assert set(entry) == TOPIC_KEYS
    assert (entry["id"], entry["guild_id"], entry["channel_id"]) == (str(topic_id), str(GUILD), str(CHANNEL))
    assert (entry["guild_name"], entry["channel_name"]) == ("測試伺服器", "general")
    assert (entry["row_count"], entry["exchange_count"]) == (3, 3)
    assert (entry["resolved"], entry["corrected"], entry["dissatisfied"]) == ("no", True, False)
    assert (entry["category"], entry["summary"], entry["status"]) == ("tool", "查不到伺服器", "done")
    assert (entry["config_version"], entry["mixed_version"]) == ("aaaaaaaaaaaa", True)
    assert all(isinstance(entry[k], str) for k in ("started_at", "ended_at", "analyzed_at"))


@pytest.mark.parametrize("status", ["pending", "skipped", "failed"])
def test_unanalyzed_topic_has_null_results(owner, topics_db, status):
    add_topic(topics_db, status=status, guild_id=GUILD_GONE, channel_id=CHANNEL_GONE)

    [entry] = owner.get(f"{BASE}/topics").json()["entries"]

    assert entry["status"] == status
    assert (entry["guild_name"], entry["channel_name"]) == (None, None)
    for key in ("resolved", "corrected", "dissatisfied", "category", "summary", "analyzed_at"):
        assert entry[key] is None


def test_newest_first_and_older_than_180_days_hidden(owner, topics_db):
    old = add_topic(topics_db, days_ago=179)
    new = add_topic(topics_db, days_ago=1)
    add_topic(topics_db, days_ago=181)

    entries = owner.get(f"{BASE}/topics").json()["entries"]

    assert [e["id"] for e in entries] == [str(new), str(old)]


def test_pages_with_offset(owner, topics_db):
    from starlib.ai_chat import topics

    size = topics.PAGE_SIZE
    created = [add_topic(topics_db, days_ago=(size - i) / 1000) for i in range(size + 1)]

    first = owner.get(f"{BASE}/topics").json()
    second = owner.get(f"{BASE}/topics", params={"offset": size}).json()

    assert len(first["entries"]) == size and first["has_next"] is True
    assert [e["id"] for e in second["entries"]] == [str(created[0])] and second["has_next"] is False
