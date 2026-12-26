"""記憶抽取遇到模型暫時不可用（503）時改用備援模型抽一次。"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from starlib.ai_chat import extraction, quota
from starlib.utils import nowtz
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
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"facts": [FACT]})])


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


@pytest.fixture
def recorded(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(quota, "record", lambda guild_id, user_id, tokens, *, count_call: calls.append(count_call))
    return calls


def extract(flaky: FlakyModel, user_id: int) -> bool:
    with extraction.extract_agent.override(model=flaky.model):
        return asyncio.run(extraction.extract(user_id, next_guild_id(), FACT, None, said_at=nowtz()))


@pytest.fixture
def key_calls(monkeypatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(quota, "record_key_calls", calls.append)
    return calls


def test_unavailable_falls_back_once_and_the_fallback_counts_against_the_key(user, recorded, key_calls):
    flaky = FlakyModel(http_error(ModelUnavailableError, 503))

    assert extract(flaky, user) is True

    assert flaky.requests == 2
    assert [content for content, _ in memories(user)] == [FACT]
    assert recorded == [False]
    assert key_calls == [1]
