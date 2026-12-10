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


def test_mark_reply_deleted_keeps_first_time(db):
    """重複標示不覆寫第一次刪除的時間。"""
    from sqlalchemy import text

    log_id = db.session.execute(
        text(
            "INSERT INTO ai_chat.ai_message_log (at, guild_id, channel_id, kind, trigger_message_id, trigger_author_id, "
            "trigger_content, reply_message_id, reply_content, outcome, reply_deleted_at) "
            "VALUES (now(), :g, 1, 'reply', 1, 1, 'x', 2, 'y', 'replied', :first) RETURNING id"
        ),
        {"g": GUILD, "first": nowtz() - timedelta(days=1)},
    ).scalar_one()

    log.mark_reply_deleted(log_id)

    row = log.get(log_id)
    assert row is not None and row.reply_deleted_at is not None
    assert nowtz() - row.reply_deleted_at > timedelta(hours=23)
