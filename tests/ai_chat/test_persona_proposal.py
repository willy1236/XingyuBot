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
    embed_text,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
    none_mentions_dict,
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
    def test_registered_with_nullable_text_param(self):
        schema = persona_tool().tool_def.parameters_json_schema
        prop = schema["properties"]["text"]
        types = {t.get("type") for t in prop.get("anyOf", [prop])}
        assert types == {"string", "null"}, prop

    def test_valid_text_adds_persona_change(self, scene):
        set_current(scene.guild.id, "原本的補充")
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, NEW_TEXT))

        assert reply == "已加入提案，等待發話者確認"
        [item] = ctx.deps.proposal
        assert (item.key, item.label, item.permission) == ("persona", LABEL, "manage_guild")
        assert (item.before, item.after) == ("原本的補充", NEW_TEXT)

    def test_no_current_supplement_before_is_none(self, scene):
        ctx = make_ctx(scene)

        asyncio.run(call_tool(ctx, NEW_TEXT))

        [item] = ctx.deps.proposal
        assert item.before is None

    def test_none_means_clear(self, scene):
        set_current(scene.guild.id, "原本的補充")
        ctx = make_ctx(scene)

        asyncio.run(call_tool(ctx, None))

        [item] = ctx.deps.proposal
        assert (item.before, item.after) == ("原本的補充", None)

    @pytest.mark.parametrize(
        ("value", "reason"),
        [("字" * 501, "補充說明不能超過 500 字"), ("   ", "補充說明不能是空的，要清除請用 /ai persona clear")],
        ids=["too_long", "blank"],
    )
    def test_invalid_text_returns_reason_and_not_added(self, scene, value, reason):
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, value))

        assert reason in reply
        assert ctx.deps.proposal == []

    def test_without_manage_server_is_denied(self, scene):
        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, NEW_TEXT))

        assert "Manage Server" in reply
        assert ctx.deps.proposal == []

    def test_proposing_twice_keeps_one_item(self, scene):
        ctx = make_ctx(scene)

        asyncio.run(call_tool(ctx, "第一版"))
        reply = asyncio.run(call_tool(ctx, "第二版"))

        assert reply == "已更新提案中的這一項"
        assert [i.after for i in ctx.deps.proposal] == ["第二版"]


class TestPersonaChangeApply:
    def _item(self, scene, value):
        ctx = make_ctx(scene)
        asyncio.run(call_tool(ctx, value))
        [item] = ctx.deps.proposal
        return item

    def test_apply_writes_new_text(self, scene):
        set_current(scene.guild.id, "原本的補充")
        item = self._item(scene, NEW_TEXT)

        asyncio.run(item.apply(scene.guild))

        assert current(scene.guild.id) == NEW_TEXT

    def test_apply_clear_removes_supplement(self, scene):
        set_current(scene.guild.id, "原本的補充")
        item = self._item(scene, None)

        asyncio.run(item.apply(scene.guild))

        assert current(scene.guild.id) is None

    def test_changed_by_command_raises_conflict_with_current_value(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        set_current(scene.guild.id, "原本的補充")
        item = self._item(scene, NEW_TEXT)
        set_current(scene.guild.id, "另一位管理員用指令改的")

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(item.apply(scene.guild))

        assert "另一位管理員用指令改的" in item.render_current(caught.value.current)
        assert current(scene.guild.id) == "另一位管理員用指令改的"

    def test_cleared_by_command_raises_conflict_deleted(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        set_current(scene.guild.id, "原本的補充")
        item = self._item(scene, NEW_TEXT)
        set_current(scene.guild.id, None)

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(item.apply(scene.guild))

        assert caught.value.deleted
        assert current(scene.guild.id) is None

    def test_added_by_command_when_none_before_raises_conflict(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        item = self._item(scene, NEW_TEXT)
        set_current(scene.guild.id, "搶先設定的")

        with pytest.raises(SettingConflict):
            asyncio.run(item.apply(scene.guild))

        assert current(scene.guild.id) == "搶先設定的"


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
    def test_proposal_embed_and_view_in_the_same_reply(self, scene, persona_file):
        from starDiscord.ai_chat.proposal import ProposalView

        set_current(scene.guild.id, "原本的補充")

        _, sent = run_pipeline(scene, NEW_TEXT)

        scene.trigger.reply.assert_awaited_once()
        call = scene.trigger.reply.await_args
        assert (call.args[0] if call.args else call.kwargs["content"]) == REPLY_TEXT
        assert call.kwargs.get("allowed_mentions").to_dict() == none_mentions_dict()
        assert isinstance(call.kwargs.get("view"), ProposalView)
        assert f"{LABEL}：原本的補充 → {NEW_TEXT}" in embed_text(call.kwargs.get("embed"))
        assert scene.channel.send.await_count == 0, "提案與回覆要在同一則訊息"

    def test_pending_proposal_is_recorded(self, scene, persona_file):
        _, sent = run_pipeline(scene, NEW_TEXT)

        [row] = proposal_rows(scene.guild.id)
        assert row["status"] == "pending"
        assert (row["channel_id"], row["user_id"], row["message_id"]) == (scene.channel.id, scene.speaker.id, sent.id)
        assert row["created_at"] is not None and row["decided_at"] is None
        assert [(i["label"], i["before"], i["after"]) for i in row["items"]] == [(LABEL, None, NEW_TEXT)]

    def test_confirm_applies_and_marks_applied(self, scene, persona_file):
        _, sent = run_pipeline(scene, NEW_TEXT)
        view = scene.trigger.reply.await_args.kwargs["view"]
        view.message = sent

        asyncio.run(press(view, "確認", scene.speaker, sent))

        assert current(scene.guild.id) == NEW_TEXT
        [row] = proposal_rows(scene.guild.id)
        assert row["status"] == "applied"
        assert [i["result"] for i in row["items"]] == ["ok"]

    def test_changed_by_command_before_confirm_shows_conflict_and_keeps_other_value(self, scene, persona_file):
        _, sent = run_pipeline(scene, NEW_TEXT)
        view = scene.trigger.reply.await_args.kwargs["view"]
        view.message = sent
        set_current(scene.guild.id, "另一位管理員用指令改的")

        asyncio.run(press(view, "確認", scene.speaker, sent))

        final = sent.edit.await_args
        rendered = embed_text(final.kwargs.get("embed")) + (final.kwargs.get("content") or "")
        assert "設定已被變更" in rendered and "另一位管理員用指令改的" in rendered
        assert current(scene.guild.id) == "另一位管理員用指令改的"

    def test_without_manage_server_no_proposal_and_model_told_permission(self, scene, persona_file):
        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.channel.permissions_for = MagicMock(return_value=discord.Permissions.all())

        scripted, _ = run_pipeline(scene, NEW_TEXT)

        call = scene.trigger.reply.await_args
        assert call.kwargs.get("view") is None
        assert call.kwargs.get("embed") is None
        assert any("Manage Server" in r for r in scripted.tool_returns), scripted.tool_returns
        assert proposal_rows(scene.guild.id) == []
        assert current(scene.guild.id) is None

    def test_reply_without_proposal_has_no_view(self, scene, persona_file):
        from starDiscord.ai_chat.agent import reply_agent
        from starDiscord.ai_chat.pipeline import handle_message

        model = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("你好")]))
        with reply_agent.override(model=model):
            asyncio.run(handle_message(scene.bot, scene.trigger))

        call = scene.trigger.reply.await_args
        assert call.kwargs.get("view") is None
        assert proposal_rows(scene.guild.id) == []
