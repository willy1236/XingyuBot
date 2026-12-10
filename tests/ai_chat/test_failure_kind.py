"""A-20：`classify_failure` 的 `FailureKind` 對照表，逐列驗證。"""

from __future__ import annotations

import asyncio
from enum import Enum
from typing import get_args

import pytest
from pydantic_ai import Agent
from pydantic_ai.capabilities import RaiseContentFilterError
from pydantic_ai.exceptions import (
    ContentFilterError,
    IncompleteToolCall,
    ModelAPIError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelOverloadedError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
    RunTimedOut,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.function import FunctionModel

from starlib.ai_chat import model


def _filtered(details: dict) -> ContentFilterError:
    def fn(messages, info):
        return ModelResponse(parts=[], finish_reason="content_filter", provider_details=details)

    agent = Agent(FunctionModel(fn), retries={"output": 0}, capabilities=[RaiseContentFilterError()])
    with pytest.raises(ContentFilterError) as caught:
        asyncio.run(agent.run("hi"))
    return caught.value


def _http(category, status: int) -> ModelHTTPError:
    return ModelHTTPError.for_category(category, status_code=status, model_name="m")


ROWS = [
    ("safety_response", lambda: _filtered({"finish_reason": "SAFETY"}), "safety"),
    ("safety_prompt", lambda: _filtered({"block_reason": "OTHER"}), "safety"),
    ("request_limit", lambda: UsageLimitExceeded("request_limit of 5"), "request_limit"),
    ("model_timeout", lambda: ModelTimeoutError("m", "timed out"), "timeout"),
    ("request_timeout", lambda: ModelRequestTimeout("m", 30), "timeout"),
    ("run_timed_out", lambda: RunTimedOut("timed out"), "timeout"),
    ("builtin_timeout", lambda: TimeoutError(), "timeout"),
    ("unavailable", lambda: _http(ModelUnavailableError, 503), "unavailable"),
    ("overloaded", lambda: _http(ModelOverloadedError, 529), "unavailable"),
    ("rate_limit", lambda: _http(ModelRateLimitError, 429), "rate_limited"),
    ("quota", lambda: _http(ModelQuotaExceededError, 429), "rate_limited"),
    ("context", lambda: _http(ModelContextWindowExceededError, 400), "context_too_long"),
    ("connection", lambda: ModelConnectionError("m", "reset"), "connection"),
    ("server_error", lambda: _http(ModelServerError, 500), "api_error"),
    ("plain_http", lambda: ModelHTTPError(400, "m", {"error": "bad"}), "api_error"),
    ("plain_api", lambda: ModelAPIError("m", "boom"), "api_error"),
    ("recitation", lambda: _filtered({"finish_reason": "RECITATION"}), "bad_response"),
    ("unexpected", lambda: UnexpectedModelBehavior("Exceeded maximum output retries"), "bad_response"),
    ("incomplete_tool_call", lambda: IncompleteToolCall("cut"), "bad_response"),
    ("other", lambda: RuntimeError("boom"), "internal"),
]


@pytest.mark.parametrize(("build", "expected"), [(b, e) for _, b, e in ROWS], ids=[r[0] for r in ROWS])
def test_table_row(build, expected):
    assert model.classify_failure(build()) == expected


def _all_kinds() -> set[str]:
    kind = model.FailureKind
    if isinstance(kind, type) and issubclass(kind, Enum):
        return {m.value for m in kind}
    return set(get_args(getattr(kind, "__value__", kind)))


def test_every_kind_except_send_failed_is_produced_by_some_row():
    assert _all_kinds() == {expected for _, _, expected in ROWS} | {"send_failed"}
