"""X 推文輪詢：rettiwt 是同步呼叫，不能在 event loop 的執行緒上跑。"""

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from starDiscord.cmds import task as task_module


def test_timeline_query_runs_off_the_event_loop(monkeypatch):
    after = datetime(2026, 1, 1, tzinfo=UTC)
    calls = []

    def get_user_timeline(user_id, after=None):
        calls.append((user_id, after, threading.get_ident()))

    sqldb = MagicMock()
    sqldb.get_community_caches.return_value = {"123": SimpleNamespace(value=after)}
    monkeypatch.setattr(task_module, "sclient", SimpleNamespace(sqldb=sqldb))
    monkeypatch.setattr(task_module, "cli_api", SimpleNamespace(get_user_timeline=get_user_timeline))

    asyncio.run(task_module.task(MagicMock()).notify_twitter_tweet_updates())

    [(user_id, used_after, thread_id)] = calls
    assert (user_id, used_after) == ("123", after)
    assert thread_id != threading.get_ident()
