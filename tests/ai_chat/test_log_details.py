"""A-20：每筆對話紀錄的失敗原因、請求次數、token、耗時。

不能自動測：「對話紀錄」頁的畫面（前端另一個 repo）。插話路徑（A-16）尚未實作，不測。
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelRateLimitError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelResponse

from starlib.ai_chat import memory, quota
from tests.ai_chat.analytics import (  # noqa: F401  pytest fixtures
    call_tools,
    chat,
    mention,
    persona_file,
    run_pipeline,
    say,
    script,
)
from tests.ai_chat.fakes import patch_seam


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


def test_tool_rounds_sum_requests_and_tokens(chat):
    row = run_pipeline(
        chat,
        script(
            call_tools(("lookup_member_memory", {"user_id": "1"}), input_tokens=100, output_tokens=7),
            say(input_tokens=150, output_tokens=30),
        ),
    ).row

    assert (row["sent_requests"], row["input_tokens"], row["output_tokens"]) == (2, 250, 37)


def test_memory_extraction_is_not_counted(chat, monkeypatch):
    async def extract(*args):
        return False

    # 抽取另外跑自己的模型呼叫，紀錄的次數與 token 只算回覆用的主模型
    patch_seam(monkeypatch, memory, "extract", extract)

    row = run_pipeline(chat, script(say(input_tokens=11, output_tokens=3))).row

    assert (row["sent_requests"], row["input_tokens"], row["output_tokens"]) == (1, 11, 3)


def test_503_then_success_counts_two_requests(chat):
    row = run_pipeline(chat, script(unavailable(), say())).row

    assert (row["outcome"], row["failure_kind"], row["sent_requests"]) == ("replied", None, 2)


FAILURES = {
    "unavailable": (lambda: script(unavailable()), "error", 2),
    "timeout": (lambda: script(ModelTimeoutError("m", "timed out")), "error", 1),
    "rate_limited": (
        lambda: script(ModelHTTPError.for_category(ModelRateLimitError, status_code=429, model_name="m")),
        "error",
        1,
    ),
    "request_limit": (lambda: script(lookup()), "error", 5),
    "safety": (lambda: script(blocked()), "safety_blocked", 1),
}


@pytest.mark.parametrize("kind", FAILURES)
def test_failure_kind_is_recorded(chat, monkeypatch, kind):
    from starDiscord.ai_chat import safety

    patch_seam(monkeypatch, safety, "report_blocked", AsyncMock())
    build, outcome, requests = FAILURES[kind]

    row = run_pipeline(chat, build()).row

    assert (row["outcome"], row["failure_kind"], row["sent_requests"]) == (outcome, kind, requests)
    assert row["duration_ms"] is not None
    assert len(row["config_version"]) == 12


@pytest.mark.parametrize("kind", ["unavailable", "timeout", "rate_limited"])
def test_failure_without_model_response_has_zero_tokens(chat, kind):
    row = run_pipeline(chat, FAILURES[kind][0]()).row

    assert (row["input_tokens"], row["output_tokens"]) == (0, 0)


def test_discord_send_failure_is_send_failed(chat):
    message = mention(chat)
    message.reply = AsyncMock(side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom"))

    row = run_pipeline(chat, script(say(input_tokens=40, output_tokens=8)), message=message).row

    assert (row["outcome"], row["failure_kind"]) == ("error", "send_failed")
    assert (row["sent_requests"], row["input_tokens"], row["output_tokens"]) == (1, 40, 8)
    assert row["duration_ms"] is not None and row["config_version"] is not None


def test_request_limit_with_partial_proposal_is_replied_and_marked(chat, monkeypatch):
    from starDiscord.ai_chat.proposal import ProposalView

    async def post(self, send, channel_id):
        return await send()

    monkeypatch.setattr(ProposalView, "post", post)
    chat.member.guild_permissions = discord.Permissions(manage_guild=True)

    row = run_pipeline(chat, script(call_tools(("propose_persona", {"text": "說話溫柔"})))).row

    assert (row["outcome"], row["failure_kind"], row["sent_requests"]) == ("replied", "request_limit", 5)


def test_limited_row_has_zero_requests_and_no_version_or_duration(chat, monkeypatch):
    patch_seam(monkeypatch, quota, "check", lambda guild_id, user_id: "limited")

    row = run_pipeline(chat).row

    assert (row["outcome"], row["sent_requests"], row["failure_kind"]) == ("limited", 0, None)
    assert (row["config_version"], row["duration_ms"]) == (None, None)


@pytest.fixture
def stopwatch(monkeypatch):
    """`time.monotonic` 加上可跳躍的偏移；`stopwatch(秒)` 讓時間前進。"""
    real = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + offset[0])

    def advance(seconds: float) -> None:
        offset[0] += seconds

    return advance


def test_duration_covers_trigger_to_reply_sent(chat, stopwatch):
    message = mention(chat)
    send = message.reply.side_effect

    def slow_send(*args, **kwargs):
        stopwatch(3)
        return send(*args, **kwargs)

    message.reply.side_effect = slow_send

    def slow_model():
        stopwatch(7)
        return say()

    row = run_pipeline(chat, script(slow_model), message=message).row

    assert 10_000 <= row["duration_ms"] < 15_000


def test_duration_of_failure_includes_model_time(chat, stopwatch):
    def slow_failure():
        stopwatch(7)
        return ModelTimeoutError("m", "timed out")

    row = run_pipeline(chat, script(slow_failure)).row

    assert 7_000 <= row["duration_ms"] < 12_000
