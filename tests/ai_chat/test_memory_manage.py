"""A-15：`starlib.ai_chat.memory` 的 `list_for`／`delete`／`delete_all`／`set_disabled`／`is_disabled`，
以及關閉記憶後 `extract`、`context_for`、`memories_in_guild` 與管線的行為。

約定：`list_for(user_id)` 回傳 `AIMemory` 列（`id`、`content`、`source_guild_id`、`created_at`），
session 釋放後屬性仍可讀。記憶與偏好走真的測試資料庫。
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    call_text,
    delete_rows_if_table,
    make_bot,
    make_channel,
    make_guild,
    make_member,
    make_message,
    next_id,
)

pytestmark = pytest.mark.usefixtures("real_memory")


def memory_module():
    from starlib.ai_chat import memory

    return memory


def released(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    finally:
        real_sqldb.release_session()


def call(name: str, *args, **kwargs):
    return released(getattr(memory_module(), name), *args, **kwargs)


def add_memory(user_id: int, guild_id: int, content: str) -> None:
    with real_sqldb.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ai_chat.ai_memory (user_id, content, source_guild_id, created_at) "
                "VALUES (:u, :c, :g, now())"
            ),
            {"u": user_id, "c": content, "g": guild_id},
        )


def contents(user_id: int) -> set[str]:
    with real_sqldb.engine.connect() as conn:
        rows = conn.execute(text("SELECT content FROM ai_chat.ai_memory WHERE user_id = :u"), {"u": user_id})
        return {r.content for r in rows}


@pytest.fixture
def new_user(real_memory):
    users: list[int] = []

    def _new() -> int:
        user_id = next_id()
        users.append(user_id)
        real_memory.append(user_id)
        return user_id

    yield _new
    if users:
        delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_memory_pref", "user_id = ANY(:ids)", {"ids": users})


@pytest.fixture
def user(new_user) -> int:
    return new_user()


def extract(facts: list[str], user_id: int, guild_id: int) -> bool:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"facts": facts})])

    from starlib.ai_chat import extraction

    with extraction.extract_agent.override(model=FunctionModel(respond)):
        return asyncio.run(extraction.extract(user_id, guild_id, "我喜歡貓", None, said_at=nowtz()))


def test_disabled_member_can_still_chat(user, enable_ai, model):
    from starDiscord.ai_chat import pipeline

    bot = make_bot()
    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    speaker = make_member(guild, user_id=user)
    add_memory(user, guild.id, "我喜歡貓")
    call("set_disabled", user, True)
    trigger = make_message(channel, speaker, f"{bot.user.mention} 我住台南", mentions=[bot.user])
    model.reply = "你好"
    from starlib.ai_chat import extraction

    extracted = FunctionModel(
        lambda messages, info: ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"facts": ["我住台南"]})])
    )

    async def run():
        assert await pipeline.handle_message(bot, trigger) is Handling.RESPONDED
        await pipeline.drain_background()

    with extraction.extract_agent.override(model=extracted):
        asyncio.run(run())

    assert call_text(trigger.reply.await_args) == "你好"
    assert "我喜歡貓" not in model.seen_text()
    assert contents(user) == {"我喜歡貓"}
