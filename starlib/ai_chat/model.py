"""AI 對話共用的 Gemini 模型與設定；所有 agent 都經這裡取得模型，不在別處建 `GoogleModel`。

主回覆與主動插話用 `chat_model()`，記憶抽取用 `memory_model()`。Google 的每日次數以 project、模型分開計算，
抽取若用主回覆的模型，每次對話會佔兩次 3.5 Flash Lite 的額度；Gemma 4 的免費額度另計（30 RPM、14.4K RPD）。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from google.genai.types import HarmBlockThreshold, HarmCategory
from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAPIError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelTimeoutError,
    ModelUnavailableError,
    RunTimedOut,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.run import AgentRunResult

from sentry_bootstrap import require_ai_context
from starlib.database import APIType, sqldb

# 免費方案每日額度：3.5 Flash Lite 500 次，其他 Flash 只有 20 次
MODEL_NAME = "gemini-3.5-flash-lite"
#: 實測回應要 18～55 秒以上，偶爾 503；只能用在不擋回覆的背景抽取。只支援 tool output（NativeOutput 會在 JSON 後多吐 ```）
MEMORY_MODEL_NAME = "gemma-4-31b-it"
#: 主回覆單次請求的逾時秒數；記憶抽取比這慢得多，由 pipeline 的 `EXTRACT_TIMEOUT_SECONDS` 限制
CHAT_TIMEOUT_SECONDS = 30
CREDENTIAL_SEQ = 6

_SAFETY_CATEGORIES = (
    HarmCategory.HARM_CATEGORY_HARASSMENT,
    HarmCategory.HARM_CATEGORY_HATE_SPEECH,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
)

_models: dict[str, GoogleModel] = {}


def chat_model() -> GoogleModel:
    """第一次呼叫才讀 key 建立，之後回同一個物件；import 時不查 DB。會讀 DB，第一次要在 thread 或 bot 啟動前呼叫。"""
    require_ai_context()
    return _cached(MODEL_NAME, GoogleModelSettings(timeout=CHAT_TIMEOUT_SECONDS))


def memory_model() -> GoogleModel:
    """記憶抽取用的模型，與主回覆同一把 key；建立規則同 `chat_model()`。"""
    require_ai_context()
    return _cached(MEMORY_MODEL_NAME)


def _cached(name: str, settings: GoogleModelSettings | None = None) -> GoogleModel:
    model = _models.get(name)
    if model is None:
        try:
            key = sqldb.get_access_token(APIType.Google, CREDENTIAL_SEQ).access_token
        finally:
            sqldb.release_session()
        model = _models[name] = GoogleModel(name, provider=GoogleProvider(api_key=key), settings=settings)
    return model


def model_settings() -> GoogleModelSettings:
    """safety 一律 BLOCK_ONLY_HIGH；`max_retries=0` 讓失敗的請求不重送（Google client 預設也不重試，這裡寫死）。"""
    return GoogleModelSettings(
        google_safety_settings=[
            {"category": c, "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH} for c in _SAFETY_CATEGORIES
        ],
        max_retries=0,
    )


@dataclass(frozen=True)
class Call:
    """一次嘗試要送什麼。"""

    prompt: str
    model: Model
    #: 疊在 `model_settings()` 上
    settings: GoogleModelSettings = field(default_factory=GoogleModelSettings)
    #: 其餘交給 `Agent.run` 的參數
    options: dict[str, Any] = field(default_factory=dict)


async def run_agent[D, O](
    agent: Agent[D, O],
    attempt: Callable[[int], Awaitable[Call | None]],
    *,
    attempts: int = 1,
    retry_if: Callable[[list[ModelMessage]], bool] = lambda _: True,
    delay: float = 0,
    timeout: float | None = None,
    trace: list[ModelMessage] | None = None,
) -> AgentRunResult[O] | None:
    """模型呼叫的唯一入口。模型暫時不可用（503）且 `retry_if` 同意時，隔 `delay` 秒再嘗試。

    `attempt(n)` 組出第 n 次嘗試，回 None 表示放棄，整個回 None。`trace` 收最後一次嘗試的訊息，失敗時也拿得到。
    `timeout` 是單次嘗試整段的期限。
    """
    for n in range(attempts):
        call = await attempt(n)
        if call is None:
            break
        # 失敗的 run 沒有 result，經 capture 才拿得到失敗前的訊息
        with capture_run_messages() as messages:
            try:
                return await asyncio.wait_for(
                    agent.run(
                        call.prompt,
                        model=call.model,
                        model_settings={**model_settings(), **call.settings},
                        **call.options,
                    ),
                    timeout,
                )
            except ModelUnavailableError:
                if n + 1 == attempts or not retry_if(messages):
                    raise
            finally:
                if trace is not None:
                    trace[:] = messages
        await asyncio.sleep(delay)
    return None


# Pydantic AI 把這些 Gemini finish reason 都轉成 content_filter；RECITATION（引用受版權內容）不算 safety
_SAFETY_FINISH_REASONS = frozenset(
    {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "MODEL_ARMOR"}
)
_REASON_IN_MESSAGE = re.compile(r"(Finish|Block) reason: '([A-Z_]+)'")
# `UnexpectedModelBehavior.__str__` 在 message 與 body 之間放的分隔
_BODY_SEPARATOR = ", body:\n"


#: 失敗原因；`send_failed` 由 pipeline 在回覆送不出去時指定，其餘由 `classify_failure` 產生
FailureKind = Literal[
    "safety",
    "request_limit",
    "timeout",
    "unavailable",
    "rate_limited",
    "context_too_long",
    "connection",
    "api_error",
    "bad_response",
    "internal",
    "send_failed",
]

# 由上往下取第一個符合的：子類要排在父類前面（`ModelTimeoutError` 也是 `ModelConnectionError`）
_FAILURE_TYPES: tuple[tuple[tuple[type[BaseException], ...], FailureKind], ...] = (
    ((UsageLimitExceeded,), "request_limit"),
    ((ModelTimeoutError, ModelRequestTimeout, RunTimedOut, TimeoutError), "timeout"),
    ((ModelUnavailableError,), "unavailable"),
    ((ModelRateLimitError, ModelQuotaExceededError), "rate_limited"),
    ((ModelContextWindowExceededError,), "context_too_long"),
    ((ModelConnectionError,), "connection"),
    ((ModelAPIError,), "api_error"),
    ((UnexpectedModelBehavior,), "bad_response"),
)


def classify_failure(exc: BaseException) -> FailureKind:
    """模型呼叫失敗的分類，是唯一的分類函式。

    Gemini 擋下內容時 HTTP 仍是 200，Pydantic AI 丟 `ContentFilterError`，原因在 body（序列化的 ModelResponse）
    的 `provider_details`：回應被擋是 `finish_reason`，prompt 被擋是 `block_reason`（任何值都算 safety）。
    其他原因的 `ContentFilterError` 是 bad_response。
    """
    if isinstance(exc, ContentFilterError):
        finish_reason, block_reason = _reasons(exc)
        if block_reason is not None or finish_reason in _SAFETY_FINISH_REASONS:
            return "safety"
    return next((kind for types, kind in _FAILURE_TYPES if isinstance(exc, types)), "internal")


def failure_reason(detail: str) -> str | None:
    """從 `str(exc)` 取出擋下原因（block reason 優先於 finish reason）；取不到回 None。"""
    finish_reason, block_reason = _parse_reasons(detail, None)
    return block_reason or finish_reason


def _reasons(exc: ContentFilterError) -> tuple[str | None, str | None]:
    return _parse_reasons(exc.message, exc.body)


def _parse_reasons(message: str, body: str | None) -> tuple[str | None, str | None]:
    """`body` 是序列化的 ModelResponse 清單；沒給時從 `message` 裡找 `str(exc)` 附上的 body。"""
    if body is None:
        message, sep, rest = message.partition(_BODY_SEPARATOR)
        body = rest if sep else None
    try:
        responses = json.loads(body or "")
        details = responses[-1].get("provider_details") or {}
        return details.get("finish_reason"), details.get("block_reason")
    except ValueError, LookupError, AttributeError, TypeError:
        pass
    m = _REASON_IN_MESSAGE.search(message)
    if m is None:
        return None, None
    return (m[2], None) if m[1] == "Finish" else (None, m[2])
