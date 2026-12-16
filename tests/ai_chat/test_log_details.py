"""A-20：每筆對話紀錄的失敗原因、請求次數、token、耗時。

不能自動測：「對話紀錄」頁的畫面（前端另一個 repo）。插話路徑（A-16）尚未實作，不測。
"""

from __future__ import annotations

import time

import pytest
from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelResponse

from tests.ai_chat.analytics import (  # noqa: F401  pytest fixtures
    call_tools,
    chat,
    mention,
    persona_file,
    run_pipeline,
    say,
    script,
)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    from starDiscord.ai_chat import agent

    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)


def unavailable():
    return ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m")


def lookup():
    return call_tools(("lookup_member_memory", {"user_id": "1"}))


def blocked():
    return ModelResponse(parts=[], finish_reason="content_filter", provider_details={"finish_reason": "SAFETY"})


def test_success_records_requests_tokens_duration_and_version(chat):
    result = run_pipeline(chat, script(say(input_tokens=100, output_tokens=20)))

    row = result.row
    assert row["outcome"] == "replied"
    assert row["failure_kind"] is None
    assert (row["sent_requests"], row["input_tokens"], row["output_tokens"]) == (1, 100, 20)
    assert isinstance(row["duration_ms"], int) and 0 <= row["duration_ms"] < 30_000
    assert len(row["config_version"]) == 12


@pytest.fixture
def stopwatch(monkeypatch):
    """`time.monotonic` 加上可跳躍的偏移；`stopwatch(秒)` 讓時間前進。"""
    real = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + offset[0])

    def advance(seconds: float) -> None:
        offset[0] += seconds

    return advance
