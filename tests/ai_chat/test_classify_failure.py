"""A-02：`classify_failure` 對 Gemini 失敗的分類。

safety 的案例照 2026-12-10 對 gemini-3.5-flash-lite 的實測：回應被擋時 HTTP 200、parts 為空、
`provider_details.finish_reason == "SAFETY"`，Pydantic AI 丟 `ContentFilterError`。
這裡用 FunctionModel 回同樣的 ModelResponse，讓例外走 Pydantic AI 自己的建構路徑。
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import Agent
from pydantic_ai.capabilities import RaiseContentFilterError
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAPIError,
    ModelHTTPError,
    ModelRateLimitError,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from starlib.ai_chat.model import classify_failure


def _filtered(parts: list, details: dict) -> ContentFilterError:
    def fn(messages, info):
        return ModelResponse(parts=parts, finish_reason="content_filter", provider_details=details)

    agent = Agent(FunctionModel(fn), retries={"output": 0}, capabilities=[RaiseContentFilterError()])
    with pytest.raises(ContentFilterError) as caught:
        asyncio.run(agent.run("hi"))
    return caught.value


@pytest.mark.parametrize(
    ("parts", "details", "expected"),
    [
        ([], {"finish_reason": "SAFETY"}, "safety"),
        ([TextPart("前半段")], {"finish_reason": "SAFETY"}, "safety"),
        ([], {"finish_reason": "PROHIBITED_CONTENT"}, "safety"),
        ([], {"finish_reason": "BLOCKLIST"}, "safety"),
        ([], {"finish_reason": "SPII"}, "safety"),
        ([], {"block_reason": "SAFETY"}, "safety"),
        ([], {"block_reason": "OTHER"}, "safety"),
        ([], {"block_reason": "JAILBREAK"}, "safety"),
        ([], {"finish_reason": "RECITATION"}, "bad_response"),
    ],
    ids=[
        "response_safety",
        "partial_text_safety",
        "prohibited",
        "blocklist",
        "spii",
        "prompt_safety",
        "prompt_other",
        "prompt_jailbreak",
        "recitation",
    ],
)
def test_content_filter_reasons(parts, details, expected):
    assert classify_failure(_filtered(parts, details)) == expected


def test_message_used_when_body_missing():
    assert classify_failure(ContentFilterError("Content filter triggered. Finish reason: 'SAFETY'")) == "safety"
    assert (
        classify_failure(ContentFilterError("Content filter triggered. Finish reason: 'RECITATION'")) == "bad_response"
    )


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ModelHTTPError(500, "gemini", {"error": {"message": "internal"}}), "api_error"),
        (
            ModelHTTPError.for_category(ModelRateLimitError, status_code=429, model_name="gemini"),
            "rate_limited",
        ),
        (ModelAPIError("gemini", "connection reset"), "api_error"),
        (UnexpectedModelBehavior("Exceeded maximum output retries"), "bad_response"),
        (RuntimeError("boom"), "internal"),
    ],
    ids=["http_500", "http_429", "api_error", "unexpected", "other"],
)
def test_other_failures(exc, expected):
    assert classify_failure(exc) == expected
