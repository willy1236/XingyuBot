"""A-02：`reply_agent` 的失敗行為——空回應不重打模型、safety 在部分文字後觸發也丟例外。"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.exceptions import ContentFilterError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from tests.ai_chat.fakes import make_bot, make_channel, make_guild, make_member, make_message


def _run(response: ModelResponse, calls: list) -> None:
    from starDiscord.ai_chat.agent import ChatDeps, reply_agent

    def fn(messages, info):
        calls.append(messages)
        return response

    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    member = make_member(guild)
    deps = ChatDeps(bot=bot, guild=guild, channel=channel, speaker=member, trigger=make_message(channel, member, "hi"))
    with reply_agent.override(model=FunctionModel(fn)):
        asyncio.run(reply_agent.run("hi", deps=deps))


def test_empty_response_fails_without_second_call():
    calls: list = []
    with pytest.raises(UnexpectedModelBehavior):
        _run(ModelResponse(parts=[], finish_reason="stop"), calls)
    assert len(calls) == 1


def test_partial_text_then_safety_raises_content_filter():
    calls: list = []
    response = ModelResponse(
        parts=[TextPart("前半段")], finish_reason="content_filter", provider_details={"finish_reason": "SAFETY"}
    )
    with pytest.raises(ContentFilterError):
        _run(response, calls)
    assert len(calls) == 1
