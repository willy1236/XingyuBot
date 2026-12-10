"""A-20：`GET /dashboard/ops/ai/logs` 帶出失敗原因、用量、耗時與設定版本。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from tests.dashboard.test_ops_ai_logs import (  # noqa: F401  pytest fixtures
    BASE,
    ENTRY_KEYS,
    add_log,
    env,
    owner,
    partial,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")

DETAIL_KEYS = {
    "failure_kind",
    "sent_requests",
    "input_tokens",
    "output_tokens",
    "duration_ms",
    "config_version",
    "base_version",
}


def set_columns(repo, log_id: int, **values) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    repo.session.execute(text(f"UPDATE ai_chat.ai_message_log SET {sets} WHERE id = :id"), {**values, "id": log_id})  # noqa: S608
    repo.session.flush()


def add_version(repo, version: str, base_version: str) -> None:
    repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_config_version (version, base_version, first_seen_at, snapshot) "
            "VALUES (:v, :b, now(), CAST(:s AS jsonb))"
        ),
        {"v": version, "b": base_version, "s": json.dumps({"persona": "p"})},
    )
    repo.session.flush()


def test_entry_carries_usage_failure_and_both_versions(owner, repo):
    log_id = add_log(repo)
    add_version(repo, "aaaaaaaaaaaa", "bbbbbbbbbbbb")
    set_columns(
        repo,
        log_id,
        failure_kind="request_limit",
        sent_requests=5,
        input_tokens=1200,
        output_tokens=34,
        duration_ms=4567,
        config_version="aaaaaaaaaaaa",
    )

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert set(entry) >= ENTRY_KEYS | DETAIL_KEYS
    assert {k: entry[k] for k in DETAIL_KEYS} == {
        "failure_kind": "request_limit",
        "sent_requests": 5,
        "input_tokens": 1200,
        "output_tokens": 34,
        "duration_ms": 4567,
        "config_version": "aaaaaaaaaaaa",
        "base_version": "bbbbbbbbbbbb",
    }


def test_rows_from_before_deploy_are_all_null(owner, repo):
    add_log(repo)

    r = owner.get(f"{BASE}/logs")

    assert r.status_code == 200, r.text
    [entry] = r.json()["entries"]
    assert {k: entry[k] for k in DETAIL_KEYS} == dict.fromkeys(DETAIL_KEYS)


def test_limited_row(owner, repo):
    log_id = add_log(repo, reply_message_id=None)
    set_columns(repo, log_id, sent_requests=0)

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert (entry["outcome"], entry["sent_requests"]) == ("limited", 0)
    assert (entry["config_version"], entry["base_version"], entry["duration_ms"]) == (None, None, None)


def test_version_whose_content_was_not_saved_still_lists(owner, repo):
    log_id = add_log(repo)
    set_columns(repo, log_id, config_version="cccccccccccc")

    [entry] = owner.get(f"{BASE}/logs").json()["entries"]

    assert (entry["config_version"], entry["base_version"]) == ("cccccccccccc", None)


def test_delete_reply_response_carries_details(owner, repo, env):
    log_id = add_log(repo)
    set_columns(repo, log_id, sent_requests=1, duration_ms=10)
    partial(env)

    entry = owner.delete(f"{BASE}/logs/{log_id}/reply").json()

    assert set(entry) >= ENTRY_KEYS | DETAIL_KEYS
    assert (entry["sent_requests"], entry["duration_ms"]) == (1, 10)
