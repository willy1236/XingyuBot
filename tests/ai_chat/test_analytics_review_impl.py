"""A-21～A-23 的實作細節：名稱替換、遮蔽的邊角、分析以外步驟的失敗、快取未就緒、統計的查詢方式。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from starlib import sqldb
from starlib.ai_chat import tool_trace
from tests.ai_chat.test_topics import RESULT, clean_db, env  # noqa: F401  pytest fixtures


def _topic_rows() -> list:
    with sqldb.engine.begin() as conn:
        return conn.execute(text("SELECT status, attempts, next_attempt_at, summary FROM ai_chat.ai_topic")).all()


@pytest.mark.parametrize("name", ["Straße"])
def test_names_changed_by_casefold_are_redacted(env, name):  # noqa: F811
    env.names[env.user] = [name]
    env.analyzer.result = {**RESULT, "summary": f"{name} 問了通知"}
    env.log(content=f"我是 {name}", reply=f"嗨 {name}")

    env.run()

    assert name not in env.analyzer.prompts[0]
    assert name not in _topic_rows()[0].summary


@pytest.mark.parametrize(
    "args",
    [
        {"password": 'ab"cdSECRET'},
    ],
)
def test_secret_with_quote_is_fully_masked(args):
    stored = tool_trace.entry("propose_persona", args, json.dumps(args), True)

    assert "SECRET" not in stored["args"] and "SECRET" not in stored["result"]
