"""A-07：用對話修改人格微調——`tools/persona.py` 的 `propose_persona`、`PersonaChange` 的套用與衝突，
以及管線把提案 embed 與 `ProposalView` 放在回覆同一則訊息、寫 `ai_proposal`。

補充說明與 `ai_proposal` 走真的測試資料庫（tool 與 View 在 bot loop 上經 thread 讀寫全域 `sqldb`），結束時清掉該伺服器的資料。
模型以 FunctionModel 依序回「呼叫 propose_persona」「文字回覆」。

不能自動測：「資訊不足時先反問、不貼提案」是模型行為，依 instructions 規則而定，要用真 Gemini 手動驗。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from tests.ai_chat.fakes import (
    delete_rows_if_table,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
)

pytestmark = pytest.mark.usefixtures("real_persona")

LABEL = "AI 人格微調"
NEW_TEXT = "大家都叫星羽「小星」，回覆時可以用這個暱稱自稱。"
REPLY_TEXT = "好的，請確認一下這個變更。"


@pytest.fixture
def persona_file(tmp_path, monkeypatch):
    from starlib.ai_chat import persona

    path = tmp_path / "persona.md"
    path.write_text("# 星羽\n\n測試用的角色設定。\n", encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield path
    persona._persona.cache_clear()


@pytest.fixture
def scene(enable_ai):
    bot = make_bot()
    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_guild=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, f"{bot.user.mention} 把人格補充改成 {NEW_TEXT}", mentions=[bot.user])
    yield SimpleNamespace(bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger)
    from starlib.ai_chat import persona

    persona.set_supplement(guild.id, None)
    real_sqldb.release_session()
    delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_proposal", "guild_id = :g", {"g": guild.id})


def make_ctx(scene):
    from starDiscord.ai_chat.agent import ChatDeps

    deps = ChatDeps(
        bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
    )
    return SimpleNamespace(deps=deps)


def persona_tool():
    from starDiscord.ai_chat.tools import persona as persona_tools

    tools = [t for t in persona_tools.TOOLS if t.name == "propose_persona"]
    assert len(tools) == 1, [t.name for t in persona_tools.TOOLS]
    return tools[0]


async def call_tool(ctx, value):
    result = persona_tool().function(ctx, text=value)
    return await result if inspect.isawaitable(result) else result


def set_current(guild_id: int, value: str | None) -> None:
    from starlib.ai_chat import persona

    persona.set_supplement(guild_id, value)
    real_sqldb.release_session()


def current(guild_id: int) -> str | None:
    from starlib.ai_chat import persona

    try:
        return persona.get_supplement(guild_id)
    finally:
        real_sqldb.release_session()


# ── propose_persona ───────────────────────────────────────


class TestProposePersona:
    def test_without_manage_server_is_denied(self, scene):
        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, NEW_TEXT))

        assert "Manage Server" in reply
        assert ctx.deps.proposal == []


class TestPersonaChangeApply:
    def _item(self, scene, value):
        ctx = make_ctx(scene)
        asyncio.run(call_tool(ctx, value))
        [item] = ctx.deps.proposal
        return item

    def test_changed_by_command_raises_conflict_with_current_value(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        set_current(scene.guild.id, "原本的補充")
        item = self._item(scene, NEW_TEXT)
        set_current(scene.guild.id, "另一位管理員用指令改的")

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(item.apply(scene.guild))

        assert "另一位管理員用指令改的" in item.render_current(caught.value.current)
        assert current(scene.guild.id) == "另一位管理員用指令改的"


# ── 管線 ──────────────────────────────────────────────────


class ScriptedModel:
    """第一次呼叫要求執行 propose_persona，拿到 tool 回傳後回文字；記錄 tool 回傳給模型的內容。"""

    def __init__(self, value):
        self.value = value
        self.tool_returns: list[str] = []
        self.model = FunctionModel(self._fn)

    def _fn(self, messages, info) -> ModelResponse:
        returns = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("propose_persona", {"text": self.value})])
        self.tool_returns = [str(p.content) for p in returns]
        return ModelResponse(parts=[TextPart(REPLY_TEXT)])


def run_pipeline(scene, value) -> tuple[ScriptedModel, MagicMock]:
    from starDiscord.ai_chat.agent import reply_agent
    from starDiscord.ai_chat.pipeline import handle_message

    scripted = ScriptedModel(value)
    sent = MagicMock(spec=discord.Message)
    sent.id = next_id()
    sent.channel = scene.channel
    sent.guild = scene.guild
    sent.edit = AsyncMock()
    scene.trigger.reply = AsyncMock(return_value=sent)
    with reply_agent.override(model=scripted.model):
        assert asyncio.run(handle_message(scene.bot, scene.trigger)) is Handling.RESPONDED
    return scripted, sent


def proposal_rows(guild_id: int) -> list:
    with real_sqldb.engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT * FROM ai_chat.ai_proposal WHERE guild_id = :g ORDER BY id"), {"g": guild_id}
            ).mappings()
        )


async def press(view, label, user, message):
    it = make_interaction(user, message)
    [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == label]
    if await view.interaction_check(it):
        await button.callback(it)
    else:
        await view.on_check_failure(it)
    return it


class TestPipeline:
    def test_confirm_applies_and_marks_applied(self, scene, persona_file):
        _, sent = run_pipeline(scene, NEW_TEXT)
        view = scene.trigger.reply.await_args.kwargs["view"]
        view.message = sent

        asyncio.run(press(view, "確認", scene.speaker, sent))

        assert current(scene.guild.id) == NEW_TEXT
        [row] = proposal_rows(scene.guild.id)
        assert row["status"] == "applied"
        assert [i["result"] for i in row["items"]] == ["ok"]
