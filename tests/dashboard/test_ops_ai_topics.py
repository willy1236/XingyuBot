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
