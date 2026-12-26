"""A-24：相處方式抽取的時序。其餘行為由 E2E `ai_member_style` 驗。

不能自動測（模型行為，要用真模型手動驗）：星羽實際照稱呼、語氣與梗回覆；與角色設定衝突時以角色設定為準；
權限、規則等要求不被抽成相處方式；轉述他人的要求不被抽取。
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from starlib import sqldb as real_sqldb
from starlib.ai_chat import extraction as extractor
from starlib.ai_chat import memory
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    delete_rows_if_table,
    extraction_model,
    next_guild_id,
    next_id,
    quoted,
    style_of,
)
from tests.ai_chat.test_memory import (
    handle,
    persona_file,  # noqa: F401  (fixture)
    scene,  # noqa: F401  (fixture)
    trigger,
)

pytestmark = pytest.mark.usefixtures("real_memory")

NICKNAME = "阿哲大王"


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


@pytest.fixture(autouse=True)
def _forget_disabled(real_memory):
    yield
    if real_memory:
        delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_memory_pref", "user_id = ANY(:ids)", {"ids": real_memory})


def set_disabled(user_id: int, disabled: bool) -> None:
    try:
        memory.set_disabled(user_id, disabled)
    finally:
        real_sqldb.release_session()


def extraction(**fields):
    """抽取 agent 這段期間回傳指定的 `Extracted` 欄位。"""
    return extractor.extract_agent.override(model=extraction_model(**fields))


# ── 順序與關閉 ────────────────────────────────────────────


def test_given_two_messages_when_handled_in_reverse_order_then_the_later_message_wins(bot, model, scene, persona_file):
    older, _ = trigger(bot, scene, "叫我舊的")
    newer, _ = trigger(bot, scene, "叫我新的")

    for message, address in ((newer, "新稱呼"), (older, "舊稱呼")):
        with extraction(address=address):
            handle(bot, message)

    rendered = style_of(scene.member.id, scene.guild.id)
    assert quoted("新稱呼") in rendered
    assert "舊稱呼" not in rendered


def test_given_memory_turned_off_while_extracting_then_the_result_is_discarded(user):
    guild = next_guild_id()

    def turn_off(messages, info: AgentInfo) -> ModelResponse:
        set_disabled(user, True)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"address": NICKNAME})])

    with extractor.extract_agent.override(model=FunctionModel(turn_off)):
        written = asyncio.run(extractor.extract(user, guild, "叫我大王", None, said_at=nowtz()))

    assert written is False
    set_disabled(user, False)
    assert style_of(user, guild) is None
