"""AI 對話共用的 Gemini 模型與設定；所有 agent 都經這裡取得模型，不在別處建 `GoogleModel`。"""

from __future__ import annotations

import json
import re
from typing import Literal

from google.genai.types import HarmBlockThreshold, HarmCategory
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider

from starlib.database import APIType, sqldb

# 免費方案每日額度：3.5 Flash Lite 500 次，其他 Flash 只有 20 次
MODEL_NAME = "gemini-3.5-flash-lite"
CREDENTIAL_SEQ = 6

_SAFETY_CATEGORIES = (
    HarmCategory.HARM_CATEGORY_HARASSMENT,
    HarmCategory.HARM_CATEGORY_HATE_SPEECH,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
)

_model: GoogleModel | None = None


def chat_model() -> GoogleModel:
    """第一次呼叫才讀 key 建立，之後回同一個物件；import 時不查 DB。會讀 DB，第一次要在 thread 或 bot 啟動前呼叫。"""
    global _model
    if _model is None:
        try:
            key = sqldb.get_access_token(APIType.Google, CREDENTIAL_SEQ).access_token
        finally:
            sqldb.release_session()
        _model = GoogleModel(MODEL_NAME, provider=GoogleProvider(api_key=key))
    return _model


def model_settings() -> GoogleModelSettings:
    """safety 一律 BLOCK_MEDIUM_AND_ABOVE；`max_retries=0` 讓失敗的請求不重送（Google client 預設也不重試，這裡寫死）。"""
    return GoogleModelSettings(
        google_safety_settings=[
            {"category": c, "threshold": HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE} for c in _SAFETY_CATEGORIES
        ],
        max_retries=0,
    )


# Pydantic AI 把這些 Gemini finish reason 都轉成 content_filter；RECITATION（引用受版權內容）不算 safety
_SAFETY_FINISH_REASONS = frozenset(
    {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "MODEL_ARMOR"}
)
_REASON_IN_MESSAGE = re.compile(r"(Finish|Block) reason: '([A-Z_]+)'")
# `UnexpectedModelBehavior.__str__` 在 message 與 body 之間放的分隔
_BODY_SEPARATOR = ", body:\n"


def classify_failure(exc: BaseException) -> Literal["safety", "error"]:
    """模型呼叫失敗的分類。

    Gemini 擋下內容時 HTTP 仍是 200，Pydantic AI 丟 `ContentFilterError`，原因在 body（序列化的 ModelResponse）
    的 `provider_details`：回應被擋是 `finish_reason`，prompt 被擋是 `block_reason`（任何值都算 safety）。
    API 錯誤（`ModelAPIError` 家族）與其他例外一律是 error。
    """
    if not isinstance(exc, ContentFilterError):
        return "error"
    finish_reason, block_reason = _reasons(exc)
    if block_reason is not None or finish_reason in _SAFETY_FINISH_REASONS:
        return "safety"
    return "error"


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
