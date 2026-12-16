"""A-04：對話紀錄（`starlib.ai_chat.log`）、30 天清除排程、第一次對話告知（`starlib.ai_chat.notices`）。

儲存層把模組的 `sqldb` 換成 `repo`（外層交易，測完 rollback），以表名與欄位名（卡上的資料設計）讀回結果；
同時觸發與管線的測試走真的測試資料庫，結束時刪掉自己寫入的列。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message, next_guild_id, next_id

ROOT = Path(__file__).resolve().parents[2]
LOG_RETENTION = "對話紀錄保留 30 天，供管理用途"
ANALYSIS_RETENTION = "對話內容會整理成分析摘要，保留 180 天"
MEMORY_HINT = "我記住了，可以用 `/memory` 管理"
OUTCOMES = ["replied", "error"]


def make_exchange(outcome: str = "replied", **overrides):
    from starlib.ai_chat.log import Exchange

    replied = outcome == "replied"
    values = dict(
        guild_id=next_guild_id(),
        channel_id=next_id(),
        kind="reply",
        trigger_message_id=next_id(),
        trigger_author_id=next_id(),
        trigger_content="<@1> 你好",
        trigger_at=nowtz(),
        reply_message_id=next_id() if replied else None,
        reply_content="你好呀" if replied else None,
        outcome=outcome,
    )
    values.update(overrides)
    return Exchange(**values)


def log_rows(session_or_conn, trigger_message_id: int) -> list:
    return list(
        session_or_conn.execute(
            text("SELECT * FROM ai_chat.ai_message_log WHERE trigger_message_id = :id ORDER BY id"),
            {"id": trigger_message_id},
        ).mappings()
    )


@pytest.fixture
def log_db(repo, monkeypatch, real_log):
    from starlib.ai_chat import log

    monkeypatch.setattr(log, "sqldb", repo, raising=False)
    return repo


# ── 對話紀錄 ──────────────────────────────────────────────


class TestRecordExchange:
    @pytest.mark.parametrize("outcome", OUTCOMES)
    def test_every_outcome_writes_one_row(self, log_db, outcome):
        from starlib.ai_chat import log

        ex = make_exchange(outcome)

        log.record_exchange(ex)

        rows = log_rows(log_db.session, ex.trigger_message_id)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["outcome"] == outcome
        assert row["kind"] == "reply"
        assert (row["guild_id"], row["channel_id"], row["trigger_author_id"]) == (
            ex.guild_id,
            ex.channel_id,
            ex.trigger_author_id,
        )
        assert row["trigger_content"] == ex.trigger_content
        assert row["reply_message_id"] == ex.reply_message_id
        assert row["reply_content"] == ex.reply_content
        assert row["reply_deleted_at"] is None
        assert row["at"] is not None


class TestPurge:
    def test_purge_deletes_older_than_30_days_and_keeps_newer(self, log_db):
        from starlib.ai_chat import log

        old, recent = make_exchange(), make_exchange()
        log.record_exchange(old)
        log.record_exchange(recent)
        for ex, days in ((old, 31), (recent, 29)):
            log_db.session.execute(
                text("UPDATE ai_chat.ai_message_log SET at = :at WHERE trigger_message_id = :id"),
                {"at": nowtz() - timedelta(days=days), "id": ex.trigger_message_id},
            )
        log_db.session.flush()

        assert log.purge_expired() >= 1

        assert log_rows(log_db.session, old.trigger_message_id) == []
        assert len(log_rows(log_db.session, recent.trigger_message_id)) == 1
        log.purge_expired()
        assert len(log_rows(log_db.session, recent.trigger_message_id)) == 1


# ── 告知 ──────────────────────────────────────────────────


class TestTakeNotices:
    def test_two_concurrent_requests_show_notice_once(self, real_notices):
        from starlib.ai_chat import notices

        user_id = next_id()
        real_notices.append(user_id)
        barrier = threading.Barrier(2)
        results: list[list[str]] = []
        errors: list[BaseException] = []

        def take():
            try:
                barrier.wait(5)
                results.append(notices.take_notices(user_id, {"log_retention"}))
            except BaseException as e:  # noqa: BLE001  回報到主 thread
                errors.append(e)
            finally:
                real_sqldb.release_session()

        threads = [threading.Thread(target=take) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        assert errors == []
        assert sorted(len(r) for r in results) == [0, 1]


# ── 管線 ──────────────────────────────────────────────────


def handle(bot, message) -> bool:
    from starDiscord.ai_chat.pipeline import handle_message

    return asyncio.run(handle_message(bot, message))


@pytest.fixture
def written_logs(real_log):
    """把觸發訊息 ID 加進回傳的串列，測試結束刪掉這些紀錄。"""
    ids: list[int] = []
    yield ids
    if ids:
        with real_sqldb.engine.begin() as conn:
            conn.execute(text("DELETE FROM ai_chat.ai_message_log WHERE trigger_message_id = ANY(:ids)"), {"ids": ids})


def db_log_rows(trigger_message_id: int) -> list:
    with real_sqldb.engine.connect() as conn:
        return log_rows(conn, trigger_message_id)


class TestPipeline:
    def test_reply_is_logged_with_sent_content(self, bot, model, enable_ai, real_notices, written_logs):
        guild = make_guild(bot)
        enable_ai(guild.id)
        channel = make_channel(guild)
        member = make_member(guild)
        real_notices.append(member.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])
        written_logs.append(msg.id)

        handle(bot, msg)

        rows = db_log_rows(msg.id)
        assert len(rows) == 1, rows
        assert rows[0]["outcome"] == "replied"
        assert rows[0]["trigger_content"] == msg.content
        assert rows[0]["reply_content"] == f"{model.reply}\n-# {LOG_RETENTION}\n-# {ANALYSIS_RETENTION}"
        assert rows[0]["reply_message_id"] is not None
