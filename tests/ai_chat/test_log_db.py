"""A-04 的 DB 實作：對話紀錄寫入與 30 天清除。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import select

from starlib.ai_chat import log
from starlib.database import AIMessageLog
from starlib.utils import nowtz

GUILD = 3100000000000000001
USER = 3100000000000000002


@pytest.fixture
def db(monkeypatch, repo):
    monkeypatch.setattr(log, "sqldb", repo)
    return repo


def exchange(outcome, *, days_ago: float = 0, reply_id=None, reply=None, message_id=1) -> log.Exchange:
    return log.Exchange(
        guild_id=GUILD,
        channel_id=3100000000000000003,
        kind="reply",
        trigger_message_id=message_id,
        trigger_author_id=USER,
        trigger_content="你好",
        trigger_at=nowtz() - timedelta(days=days_ago),
        reply_message_id=reply_id,
        reply_content=reply,
        outcome=outcome,
    )


def rows(db) -> list[AIMessageLog]:
    stmt = select(AIMessageLog).where(AIMessageLog.guild_id == GUILD).order_by(AIMessageLog.trigger_message_id)
    return list(db.session.exec(stmt.execution_options(populate_existing=True)).all())


class TestRecordExchange:
    @pytest.mark.parametrize("outcome", ["limited", "error", "safety_blocked"])
    def test_given_no_reply_outcome_then_row_without_reply(self, db, outcome):
        ex = exchange(outcome)
        log.record_exchange(ex)

        [row] = rows(db)
        assert (row.outcome, row.reply_message_id, row.reply_content) == (outcome, None, None)
        # 欄位精度到秒，寫入時四捨五入
        assert abs(row.at - ex.trigger_at) <= timedelta(seconds=1)

    def test_given_replied_then_all_fields_saved(self, db):
        ex = exchange("replied", reply_id=3100000000000000009, reply="嗨\n-# 對話紀錄保留 30 天，供管理用途")
        log.record_exchange(ex)

        [row] = rows(db)
        assert row.id is not None
        assert row.guild_id == ex.guild_id
        assert row.channel_id == ex.channel_id
        assert row.kind == "reply"
        assert row.trigger_message_id == ex.trigger_message_id
        assert row.trigger_author_id == ex.trigger_author_id
        assert row.trigger_content == "你好"
        assert row.reply_message_id == 3100000000000000009
        assert row.reply_content == ex.reply_content
        assert row.outcome == "replied"
        assert row.reply_deleted_at is None


def test_purge_expired_deletes_only_older_than_30_days(db):
    log.record_exchange(exchange("replied", days_ago=31, message_id=1))
    log.record_exchange(exchange("replied", days_ago=29, message_id=2))

    assert log.purge_expired() >= 1

    assert [row.trigger_message_id for row in rows(db)] == [2]
    assert log.purge_expired() == 0
