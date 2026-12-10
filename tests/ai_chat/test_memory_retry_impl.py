"""記憶抽取遇到模型暫時不可用（503）時重試一次。"""

from __future__ import annotations

import asyncio
import logging

import pytest
from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from starlib.ai_chat import memory, quota
from tests.ai_chat.fakes import next_guild_id, next_id
from tests.ai_chat.test_memory import memories

pytestmark = pytest.mark.usefixtures("real_memory")

FACT = "我最喜歡玩 LOL"


def http_error(category, status: int) -> ModelHTTPError:
    return ModelHTTPError.for_category(category, status_code=status, model_name="gemma")


class FlakyModel:
    """依序丟出 `errors`，丟完後回傳一條記憶。"""

    def __init__(self, *errors: Exception):
        self.errors = list(errors)
        self.requests = 0
        self.model = FunctionModel(self._fn)

    def _fn(self, messages, info: AgentInfo) -> ModelResponse:
        self.requests += 1
        if self.errors:
            raise self.errors.pop(0)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"response": [FACT]})])


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(memory, "RETRY_DELAY_SECONDS", 0, raising=False)


@pytest.fixture
def recorded(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(quota, "record", lambda guild_id, user_id, tokens, *, count_call: calls.append(count_call))
    return calls


def extract(flaky: FlakyModel, user_id: int) -> bool:
    with memory.extract_agent.override(model=flaky.model):
        return asyncio.run(memory.extract(user_id, next_guild_id(), FACT, None))


def test_unavailable_is_retried_once_and_not_counted(user, recorded):
    flaky = FlakyModel(http_error(ModelUnavailableError, 503))

    assert extract(flaky, user) is True

    assert flaky.requests == 2
    assert [content for content, _ in memories(user)] == [FACT]
    assert recorded == [False]


def test_gives_up_after_one_retry(user, recorded):
    flaky = FlakyModel(*(http_error(ModelUnavailableError, 503) for _ in range(3)))

    with pytest.raises(ModelUnavailableError):
        extract(flaky, user)

    assert flaky.requests == 2
    assert memories(user) == []


@pytest.mark.parametrize("category", [ModelRateLimitError, ModelQuotaExceededError])
def test_429_is_not_retried(user, category):
    flaky = FlakyModel(http_error(category, 429))

    with pytest.raises(category):
        extract(flaky, user)

    assert flaky.requests == 1


def test_retry_wait_stays_within_the_extract_timeout(user, monkeypatch, caplog):
    from starDiscord.ai_chat import pipeline

    monkeypatch.setattr(memory, "RETRY_DELAY_SECONDS", 30)
    monkeypatch.setattr(pipeline, "EXTRACT_TIMEOUT_SECONDS", 0.5)
    flaky = FlakyModel(http_error(ModelUnavailableError, 503))

    with caplog.at_level(logging.WARNING), memory.extract_agent.override(model=flaky.model):
        assert asyncio.run(pipeline._extract(user, next_guild_id(), FACT, None)) is False

    assert flaky.requests == 1
    assert "timed out" in caplog.text
