"""模型 503 的回報：SDK 在重試前自動送出的丟棄，重試後仍失敗由呼叫端回報的保留。"""

import asyncio
from datetime import UTC, datetime

import pytest
from google.genai.errors import ServerError
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from sentry_sdk.utils import event_from_exception

import sentry_bootstrap
from starDiscord.ai_chat import pipeline
from starlib.ai_chat import extraction


def genai_error(code: int) -> ServerError:
    return ServerError(code, {"error": {"code": code, "message": "high demand", "status": "X"}})


def unavailable() -> ModelHTTPError:
    return ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="gemma")


def is_sent(exc: Exception, mechanism: str) -> bool:
    event, hint = event_from_exception(exc, mechanism={"type": mechanism, "handled": False})
    return sentry_bootstrap.before_send(event, hint) is not None


@pytest.mark.parametrize(
    ("exc", "mechanism", "sent"),
    [
        (genai_error(503), "google_genai", False),
        (unavailable(), "pydantic_ai", False),
        (genai_error(500), "google_genai", True),
        (unavailable(), "generic", True),
    ],
    ids=["genai-503", "pydantic-ai-503", "genai-500", "reported-by-caller"],
)
def test_only_sdk_reported_503_is_dropped(exc, mechanism, sent):
    assert is_sent(exc, mechanism) is sent


def test_memory_extract_reports_final_503(monkeypatch):
    error = unavailable()
    reported = []

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(extraction, "extract", fail)
    monkeypatch.setattr(pipeline, "capture_exception_safe", lambda exc, **kwargs: reported.append(exc))

    assert asyncio.run(pipeline._extract(1, 2, "text", None, datetime.now(UTC), set())) is False
    assert reported == [error]
