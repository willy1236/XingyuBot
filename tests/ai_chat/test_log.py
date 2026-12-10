"""A-04：對話紀錄（`starlib.ai_chat.log`）、30 天清除排程、第一次對話告知（`starlib.ai_chat.notices`）。

儲存層把模組的 `sqldb` 換成 `repo`（外層交易，測完 rollback），以表名與欄位名（卡上的資料設計）讀回結果；
同時觸發與管線的測試走真的測試資料庫，結束時刪掉自己寫入的列。
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message, next_guild_id, next_id, patch_seam

ROOT = Path(__file__).resolve().parents[2]
LOG_RETENTION = "對話紀錄保留 30 天，供管理用途"
ANALYSIS_RETENTION = "對話內容會整理成分析摘要，保留 180 天"
MEMORY_HINT = "我記住了，可以用 `/memory` 管理"
OUTCOMES = ["replied", "limited", "error", "safety_blocked"]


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


@pytest.fixture
def notices_db(repo, monkeypatch, real_notices):
    from starlib.ai_chat import notices

    monkeypatch.setattr(notices, "sqldb", repo, raising=False)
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

    def test_proactive_kind_is_kept(self, log_db):
        from starlib.ai_chat import log

        ex = make_exchange(kind="proactive")

        log.record_exchange(ex)

        assert [r["kind"] for r in log_rows(log_db.session, ex.trigger_message_id)] == ["proactive"]


class TestPurge:
    def test_retention_is_30_days(self):
        from starlib.ai_chat import log

        assert log.RETENTION_DAYS == 30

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


class TestPurgeJob:
    def _add_job_call(self) -> ast.Call:
        tree = ast.parse((ROOT / "starDiscord/cmds/task.py").read_text(encoding="utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_job"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "purge_ai_message_log"
        ]
        assert len(calls) == 1, "task.py 要以 add_job(purge_ai_message_log, ...) 註冊一次"
        return calls[0]

    def test_job_registered_daily_0420(self):
        call = self._add_job_call()
        wanted = {"id", "hour", "minute", "misfire_grace_time", "max_instances"}
        kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords if kw.arg in wanted}
        assert ast.literal_eval(call.args[1]) == "cron"
        assert kwargs["id"] == "purge_ai_message_log"
        assert (kwargs["hour"], kwargs["minute"]) == (4, 20)
        assert kwargs["misfire_grace_time"] == 3600
        assert kwargs["max_instances"] == 1

    def _job_and_patch(self, monkeypatch, fake):
        from starlib.ai_chat import log

        task = importlib.import_module("starDiscord.cmds.task")
        original = log.purge_expired
        monkeypatch.setattr(log, "purge_expired", fake)
        if getattr(task, "purge_expired", None) is original:
            monkeypatch.setattr(task, "purge_expired", fake)
        return task.purge_ai_message_log

    def test_job_calls_purge_expired(self, monkeypatch):
        calls = []
        job = self._job_and_patch(monkeypatch, lambda: calls.append(1) or 0)

        asyncio.run(job())

        assert calls == [1]

    def test_job_swallows_purge_error(self, monkeypatch):
        def boom():
            raise RuntimeError("db down")

        job = self._job_and_patch(monkeypatch, boom)

        asyncio.run(job())


# ── 告知 ──────────────────────────────────────────────────


class TestTakeNotices:
    def test_first_time_returns_log_retention_then_never_again(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        user_id = next_id()
        real_notices.append(user_id)

        assert notices.take_notices(user_id, {"log_retention"}) == [LOG_RETENTION]
        assert notices.take_notices(user_id, {"log_retention"}) == []

    def test_memory_hint_text_and_once(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        user_id = next_id()
        real_notices.append(user_id)

        assert sorted(notices.take_notices(user_id, {"log_retention", "memory_hint"})) == sorted(
            [LOG_RETENTION, MEMORY_HINT]
        )
        assert notices.take_notices(user_id, {"log_retention", "memory_hint"}) == []

    def test_kinds_are_tracked_separately(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        user_id = next_id()
        real_notices.append(user_id)

        assert notices.take_notices(user_id, {"log_retention"}) == [LOG_RETENTION]
        assert notices.take_notices(user_id, {"log_retention", "memory_hint"}) == [MEMORY_HINT]

    def test_users_are_tracked_separately(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        first, second = next_id(), next_id()
        real_notices.extend([first, second])

        notices.take_notices(first, {"log_retention"})

        assert notices.take_notices(second, {"log_retention"}) == [LOG_RETENTION]

    def test_empty_candidates_return_nothing(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        assert notices.take_notices(next_id(), set()) == []

    def test_stored_in_ai_member_notice(self, notices_db, real_notices):
        from starlib.ai_chat import notices

        user_id = next_id()
        real_notices.append(user_id)
        notices.take_notices(user_id, {"log_retention"})

        rows = notices_db.session.execute(
            text("SELECT kind, shown_at FROM ai_chat.ai_member_notice WHERE user_id = :id"), {"id": user_id}
        ).all()
        assert [r.kind for r in rows] == ["log_retention"]
        assert rows[0].shown_at is not None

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
    def test_first_reply_has_retention_notice_and_later_replies_in_any_guild_do_not(
        self, bot, model, enable_ai, real_notices, written_logs
    ):
        user_id = next_id()
        real_notices.append(user_id)
        texts = []
        for _ in range(2):
            guild = make_guild(bot)
            enable_ai(guild.id)
            channel = make_channel(guild)
            member = make_member(guild, user_id=user_id)
            msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])
            written_logs.append(msg.id)

            assert handle(bot, msg) is Handling.RESPONDED

            msg.reply.assert_awaited_once()
            call = msg.reply.await_args
            texts.append(call.args[0] if call.args else call.kwargs["content"])

        assert texts[0] == f"{model.reply}\n-# {LOG_RETENTION}\n-# {ANALYSIS_RETENTION}"
        assert texts[1] == model.reply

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

    def test_limited_trigger_is_logged(self, bot, model, enable_ai, written_logs, monkeypatch):
        from starlib.ai_chat import quota

        patch_seam(monkeypatch, quota, "check", lambda guild_id, user_id: "limited")
        guild = make_guild(bot)
        enable_ai(guild.id)
        channel = make_channel(guild)
        msg = make_message(channel, make_member(guild), f"{bot.user.mention} 你好", mentions=[bot.user])
        written_logs.append(msg.id)

        handle(bot, msg)

        rows = db_log_rows(msg.id)
        assert [(r["outcome"], r["reply_message_id"], r["reply_content"]) for r in rows] == [("limited", None, None)]

    def test_model_error_is_logged(self, bot, model, enable_ai, written_logs):
        from pydantic_ai.exceptions import ModelHTTPError

        model.error = ModelHTTPError(500, "gemini", {"error": {"message": "internal"}})
        guild = make_guild(bot)
        enable_ai(guild.id)
        channel = make_channel(guild)
        msg = make_message(channel, make_member(guild), f"{bot.user.mention} 你好", mentions=[bot.user])
        written_logs.append(msg.id)

        handle(bot, msg)

        assert [r["outcome"] for r in db_log_rows(msg.id)] == ["error"]
