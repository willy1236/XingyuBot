"""A-02：`reply_agent` 的 instructions 除了 persona，還要說明 bot 是誰、該回覆哪一則、對象是誰。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from tests.ai_chat.fakes import BOT_ID, make_bot, make_channel, make_guild, make_member, make_message, make_thread

PERSONA = "PERSONA：星羽的角色設定全文"


@pytest.fixture(autouse=True)
def fixed_persona(monkeypatch):
    from starlib.ai_chat import persona

    monkeypatch.setattr(persona, "system_prompt", lambda guild_id: PERSONA)


def instructions_for(channel_factory) -> tuple[str, Any, Any, Any]:
    from starDiscord.ai_chat.agent import ChatDeps, reply_agent

    seen: list[str] = []

    def fn(messages, info):
        seen.append(info.instructions or "")
        return ModelResponse(parts=[TextPart("ok")])

    bot = make_bot()
    guild = make_guild(bot)
    guild.name = "星之伺服器"
    guild.me.display_name = "Верный"
    channel = channel_factory(guild)
    speaker = make_member(guild, name="小明")
    trigger = make_message(channel, speaker, "你認識我嗎")
    deps = ChatDeps(bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger)
    with reply_agent.override(model=FunctionModel(fn)):
        asyncio.run(reply_agent.run("對話", deps=deps))
    return seen[0], guild, channel, speaker


def test_instructions_include_persona_identity_and_target():
    text, guild, channel, speaker = instructions_for(lambda g: make_channel(g, name="聊天室"))

    assert text.startswith(PERSONA)
    assert "星之伺服器" in text
    assert "#聊天室" in text
    assert "Верный" in text
    assert str(BOT_ID) in text
    assert "小明" in text
    assert str(speaker.id) in text
    assert "【觸發訊息】" in text
    assert "你和發話者的對話" in text
    assert "頻道裡其他人的訊息" in text


def test_thread_names_thread_and_parent():
    text, _, thread, _ = instructions_for(lambda g: make_thread(make_channel(g, name="閒聊")))

    assert thread.name in text
    assert "#閒聊" in text
