"""A-21：`GET /dashboard/ops/ai/logs` 帶出 `tool_calls`。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from tests.dashboard.test_ops_ai_logs import BASE, add_log, env, owner  # noqa: F401  pytest fixtures

pytestmark = pytest.mark.usefixtures("dashboard_env")

CALLS = [
    {"name": "query_mcserver_status", "args": '{"server": "生存服"}', "result": "[遮蔽]", "ok": True},
    {"name": "no_such_tool", "args": "{}", "result": "Unknown tool", "ok": False},
]


def test_entry_carries_tool_calls_in_order(owner, repo):
    log_id = add_log(repo)
    repo.session.execute(
        text("UPDATE ai_chat.ai_message_log SET tool_calls = CAST(:c AS jsonb) WHERE id = :id"),
        {"c": json.dumps(CALLS), "id": log_id},
    )
    repo.session.flush()

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert entry["tool_calls"] == CALLS


def test_row_without_tool_calls_is_null(owner, repo):
    add_log(repo)

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert entry["tool_calls"] is None
