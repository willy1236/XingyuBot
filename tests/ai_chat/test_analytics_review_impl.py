"""A-21～A-23 的實作細節：名稱替換、遮蔽的邊角、分析以外步驟的失敗、快取未就緒、統計的查詢方式。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text

from starlib import sclient, sqldb
from starlib.ai_chat import persona, tool_trace, topics
from tests.ai_chat.test_topics import RESULT, clean_db, env  # noqa: F401  pytest fixtures


def _topic_rows() -> list:
    with sqldb.engine.begin() as conn:
        return conn.execute(text("SELECT status, attempts, next_attempt_at, summary FROM ai_chat.ai_topic")).all()


@pytest.mark.parametrize("name", ["Straße", "ﬁsh_lover", "İpek"])
def test_names_changed_by_casefold_are_redacted(env, name):  # noqa: F811
    env.names[env.user] = [name]
    env.analyzer.result = {**RESULT, "summary": f"{name} 問了通知"}
    env.log(content=f"我是 {name}", reply=f"嗨 {name}")

    env.run()

    assert name not in env.analyzer.prompts[0]
    assert name not in _topic_rows()[0].summary


def test_casefolded_spelling_is_redacted_too(env):  # noqa: F811
    env.names[env.user] = ["Straße"]
    env.log(content="STRASSE 就是我")

    env.run()

    assert "STRASSE" not in env.analyzer.prompts[0]


@pytest.mark.parametrize(
    "args",
    [
        {"password": 'ab"cdSECRET'},
        {"note": 'token=abc"SECRETPART'},
        {"note": 'password: "ab\\"cdSECRET"'},
    ],
)
def test_secret_with_quote_is_fully_masked(args):
    stored = tool_trace.entry("propose_persona", args, json.dumps(args), True)

    assert "SECRET" not in stored["args"] and "SECRET" not in stored["result"]


def test_failure_outside_model_call_backs_off(env):  # noqa: F811
    env.log()

    def broken(guild_id: int, user_id: int) -> list[str]:
        raise RuntimeError("boom")

    asyncio.run(topics.run_once(broken))

    [row] = _topic_rows()
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.next_attempt_at is not None


@pytest.mark.parametrize("bot", [None, MagicMock(is_ready=MagicMock(return_value=False))], ids=["none", "not_ready"])
def test_job_skips_when_bot_cache_is_not_ready(monkeypatch, bot):
    from starDiscord.cmds import task

    run_once = AsyncMock()
    monkeypatch.setattr(topics, "run_once", run_once)
    monkeypatch.setattr(sclient, "bot", bot)

    asyncio.run(task.analyze_ai_topics())

    run_once.assert_not_awaited()


def test_stats_aggregates_in_database():
    statements: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    event.listen(sqldb.engine, "before_cursor_execute", record)
    try:
        topics.stats()
    finally:
        event.remove(sqldb.engine, "before_cursor_execute", record)
        sqldb.release_session()

    assert any("count(" in s for s in statements)
    assert not any("ai_topic.summary" in s for s in statements)


def test_system_prompt_cannot_be_built_without_supplement():
    with pytest.raises(TypeError):
        persona.SystemPrompt("x")
    assert persona.SystemPrompt("x", None).supplement is None
