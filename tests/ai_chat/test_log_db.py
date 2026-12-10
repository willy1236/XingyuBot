"""對話紀錄的實作決定（驗收測試 `test_log.py` 沒涵蓋的部分）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import select

from starlib.ai_chat import log
from starlib.database import AIMessageLog
from starlib.utils import nowtz

GUILD = 3100000000000000001


@pytest.fixture
def db(monkeypatch, repo, real_log):
    monkeypatch.setattr(log, "sqldb", repo)
    return repo


def test_at_is_trigger_time(db):
    """`at` 存觸發訊息的時間，不是寫入時間；清除與 A-09 的查詢都以它為界。"""
    trigger_at = nowtz() - timedelta(days=3)
    log.record_exchange(
        log.Exchange(
            guild_id=GUILD,
            channel_id=3100000000000000003,
            kind="reply",
            trigger_message_id=1,
            trigger_author_id=3100000000000000002,
            trigger_content="你好",
            trigger_at=trigger_at,
            reply_message_id=None,
            reply_content=None,
            outcome="limited",
        )
    )

    [row] = db.session.exec(select(AIMessageLog).where(AIMessageLog.guild_id == GUILD)).all()
    # 欄位精度到秒，寫入時四捨五入
    assert abs(row.at - trigger_at) <= timedelta(seconds=1)
