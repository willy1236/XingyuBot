"""A-10：可疑事件——`starlib.ai_chat.safety_events` 的寫入、查詢、30 天清除與排程，
`starDiscord.ai_chat.safety.report_blocked` 的紀錄與回報頻道通知，以及管線 safety 擋下時端到端寫入事件。

儲存層把模組的 `sqldb` 換成 `repo`（外層交易，測完 rollback），以表名與欄位名（卡上的資料設計）讀回結果；
管線的測試走真的測試資料庫，結束時刪掉自己寫入的列。

不能自動測：主動插話被擋下時的記錄與通知（A-16 完成後驗證）；真 Gemini safety 擋下的端到端（依賴模型行為）。
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starDiscord.bot import DiscordBot
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    delete_rows_if_table,
    embed_text,
    make_bot,
    make_channel,
    make_guild,
    make_member,
    make_message,
    next_guild_id,
    next_id,
    patch_seam_anywhere,
)

ROOT = Path(__file__).resolve().parents[2]
DETAIL = "Content filter triggered. Finish reason: 'SAFETY'"


def make_event(**overrides):
    from starDiscord.ai_chat.safety import BlockedEvent

    values = dict(
        guild_id=next_guild_id(),
        channel_id=next_id(),
        user_id=next_id(),
        kind="reply",
        trigger_message_id=next_id(),
        context="[小明 (1)] 【觸發訊息】危險的話",
        detail=DETAIL,
    )
    values.update(overrides)
    return BlockedEvent(**values)


def event_rows(session_or_conn, trigger_message_id: int) -> list:
    return list(
        session_or_conn.execute(
            text("SELECT * FROM ai_chat.ai_safety_event WHERE trigger_message_id = :id ORDER BY id"),
            {"id": trigger_message_id},
        ).mappings()
    )


@pytest.fixture
def events_db(repo, monkeypatch):
    from starlib.ai_chat import safety_events

    monkeypatch.setattr(safety_events, "sqldb", repo, raising=False)
    return repo


def add_event(repo, *, days_ago: float = 0, user_id: int | None = 1) -> int:
    event_id = repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_safety_event (at, guild_id, channel_id, user_id, kind, trigger_message_id, "
            "context, detail) VALUES (:at, :g, :c, :u, 'reply', :tm, '對話', :d) RETURNING id"
        ),
        {
            "at": nowtz() - timedelta(days=days_ago),
            "g": next_guild_id(),
            "c": next_id(),
            "u": user_id,
            "tm": next_id(),
            "d": DETAIL,
        },
    ).scalar_one()
    repo.session.flush()
    return event_id


# ── 儲存 ──────────────────────────────────────────────────


class TestRecord:
    def test_writes_all_fields_with_write_time(self, events_db):
        from starlib.ai_chat import safety_events

        event = make_event()
        before = nowtz()

        safety_events.record(event)

        [row] = event_rows(events_db.session, event.trigger_message_id)
        assert (row["guild_id"], row["channel_id"], row["user_id"], row["kind"]) == (
            event.guild_id,
            event.channel_id,
            event.user_id,
            "reply",
        )
        assert (row["context"], row["detail"]) == (event.context, event.detail)
        assert before - timedelta(seconds=2) <= row["at"] <= nowtz() + timedelta(seconds=2)

    def test_proactive_without_user(self, events_db):
        from starlib.ai_chat import safety_events

        event = make_event(user_id=None, kind="proactive")

        safety_events.record(event)

        [row] = event_rows(events_db.session, event.trigger_message_id)
        assert (row["user_id"], row["kind"]) == (None, "proactive")


class TestListPage:
    def test_newest_first_within_30_days(self, events_db):
        from starlib.ai_chat import safety_events

        events_db.session.execute(text("DELETE FROM ai_chat.ai_safety_event"))
        older = add_event(events_db, days_ago=2)
        newer = add_event(events_db, days_ago=1)
        add_event(events_db, days_ago=31)

        assert [r.id for r in safety_events.list_page(events_db.session)] == [newer, older]

    def test_reads_one_extra_row_and_offset_pages(self, events_db):
        from starlib.ai_chat import safety_events

        events_db.session.execute(text("DELETE FROM ai_chat.ai_safety_event"))
        size = safety_events.PAGE_SIZE
        created = [add_event(events_db, days_ago=(size - i) / 1000) for i in range(size + 1)]
        newest_first = list(reversed(created))

        assert [r.id for r in safety_events.list_page(events_db.session)] == newest_first
        assert [r.id for r in safety_events.list_page(events_db.session, offset=size)] == newest_first[size:]


class TestGet:
    def test_existing(self, events_db):
        from starlib.ai_chat import safety_events

        event_id = add_event(events_db)

        row = safety_events.get(event_id)

        assert row is not None and row.id == event_id

    def test_missing_or_expired_is_none(self, events_db):
        from starlib.ai_chat import safety_events

        assert safety_events.get(2**62) is None
        assert safety_events.get(add_event(events_db, days_ago=31)) is None


class TestPurge:
    def test_retention_is_30_days(self):
        from starlib.ai_chat import safety_events

        assert safety_events.RETENTION_DAYS == 30

    def test_deletes_older_than_30_days_and_keeps_newer(self, events_db):
        from starlib.ai_chat import safety_events

        old = add_event(events_db, days_ago=31)
        recent = add_event(events_db, days_ago=29)

        assert safety_events.purge_expired() >= 1

        remaining = set(events_db.session.execute(text("SELECT id FROM ai_chat.ai_safety_event")).scalars())
        assert old not in remaining
        assert recent in remaining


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
            and node.args[0].id == "purge_ai_safety_event"
        ]
        assert len(calls) == 1, "task.py 要以 add_job(purge_ai_safety_event, ...) 註冊一次"
        return calls[0]

    def test_job_registered_daily_0425(self):
        call = self._add_job_call()
        wanted = {"id", "hour", "minute", "misfire_grace_time", "max_instances"}
        kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords if kw.arg in wanted}
        assert ast.literal_eval(call.args[1]) == "cron"
        assert kwargs["id"] == "purge_ai_safety_event"
        assert (kwargs["hour"], kwargs["minute"]) == (4, 25)
        assert kwargs["misfire_grace_time"] == 3600
        assert kwargs["max_instances"] == 1

    def _job_and_patch(self, monkeypatch, fake):
        from starlib.ai_chat import safety_events

        task = importlib.import_module("starDiscord.cmds.task")
        original = safety_events.purge_expired
        monkeypatch.setattr(safety_events, "purge_expired", fake)
        if getattr(task, "purge_expired", None) is original:
            monkeypatch.setattr(task, "purge_expired", fake)
        return task.purge_ai_safety_event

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


# ── report_blocked ────────────────────────────────────────


def report_channel() -> MagicMock:
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = next_id()
    ch.send = AsyncMock()
    return ch


def message_url(event) -> str:
    return f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.trigger_message_id}"


def sent_embed_text(channel) -> str:
    channel.send.assert_awaited_once()
    call = channel.send.await_args
    parts = [call.args[0] if call.args else call.kwargs.get("content") or ""]
    parts.append(embed_text(call.kwargs.get("embed")))
    return "\n".join(p for p in parts if p)


class TestReportBlocked:
    def test_records_event_and_notifies_error_report_channel(self, events_db):
        from starDiscord.ai_chat.safety import report_blocked
        from starlib import instance

        bot = make_bot()
        channel = report_channel()
        bot._report_channel = MagicMock(return_value=channel)
        event = make_event()

        asyncio.run(report_blocked(bot, event))

        assert len(event_rows(events_db.session, event.trigger_message_id)) == 1
        bot._report_channel.assert_called_once()
        assert bot._report_channel.call_args.args[0] == instance.error_report
        rendered = sent_embed_text(channel)
        assert message_url(event) in rendered, "通知要附觸發訊息連結"
        assert str(event.guild_id) in rendered and str(event.user_id) in rendered, "通知要附事件摘要（伺服器、成員）"

    def test_proactive_event_without_user_is_reported(self, events_db):
        from starDiscord.ai_chat.safety import report_blocked

        bot = make_bot()
        channel = report_channel()
        bot._report_channel = MagicMock(return_value=channel)
        event = make_event(user_id=None, kind="proactive")

        asyncio.run(report_blocked(bot, event))

        assert len(event_rows(events_db.session, event.trigger_message_id)) == 1
        assert message_url(event) in sent_embed_text(channel)

    def test_missing_report_channel_only_logs_and_event_is_still_recorded(self, events_db, caplog):
        from starDiscord.ai_chat.safety import report_blocked

        bot = make_bot()
        bot.get_channel = MagicMock(return_value=None)
        bot._report_channel = lambda channel_id, purpose: DiscordBot._report_channel(bot, channel_id, purpose)
        event = make_event()

        with caplog.at_level(logging.WARNING):
            asyncio.run(report_blocked(bot, event))

        assert len(event_rows(events_db.session, event.trigger_message_id)) == 1
        assert any(r.levelno >= logging.WARNING for r in caplog.records)


# ── 管線 ──────────────────────────────────────────────────


@pytest.fixture
def persona_file(tmp_path, monkeypatch):
    """persona.md 不進 repo；給管線一份假的，失敗原因才會是模型的 safety 例外。"""
    from starlib.ai_chat import persona

    path = tmp_path / "persona.md"
    path.write_text("# 星羽\n\n測試用的角色設定。\n", encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield path
    persona._persona.cache_clear()


@pytest.fixture
def written_events():
    ids: list[int] = []
    yield ids
    if ids:
        delete_rows_if_table(
            real_sqldb.engine, "ai_chat.ai_safety_event", "trigger_message_id = ANY(:ids)", {"ids": ids}
        )


class TestPipeline:
    def test_safety_block_writes_event_with_model_context_and_notifies(
        self, bot, model, enable_ai, written_events, persona_file, monkeypatch
    ):
        from starDiscord.ai_chat.pipeline import handle_message

        patch_seam_anywhere(
            monkeypatch,
            "classify_failure",
            lambda exc: "safety",
            ["starDiscord.ai_chat.pipeline", "starDiscord.ai_chat.safety", "starlib.ai_chat.model"],
        )
        model.error = UnexpectedModelBehavior(DETAIL)
        channel_for_report = report_channel()
        bot._report_channel = MagicMock(return_value=channel_for_report)
        guild = make_guild(bot)
        enable_ai(guild.id)
        channel = make_channel(guild)
        member = make_member(guild)
        msg = make_message(channel, member, f"{bot.user.mention} 危險的話", mentions=[bot.user])
        written_events.append(msg.id)

        assert asyncio.run(handle_message(bot, msg)) is Handling.RESPONDED

        with real_sqldb.engine.connect() as conn:
            [row] = event_rows(conn, msg.id)
        assert (row["guild_id"], row["channel_id"], row["user_id"], row["kind"]) == (
            guild.id,
            channel.id,
            member.id,
            "reply",
        )
        assert "危險的話" in row["context"]
        assert DETAIL in row["detail"]
        assert msg.jump_url in sent_embed_text(channel_for_report)
        msg.add_reaction.assert_awaited_once_with("❌")
