"""A-07 × A-08：同一則回覆同時帶提案與記憶提示時，補提示的編輯不能動到提案的 embed 與按鈕。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord

from starDiscord.ai_chat.pipeline import Handling
from starlib.ai_chat import extraction, notices
from tests.ai_chat.fakes import next_id
from tests.ai_chat.test_persona_proposal import (  # noqa: F401  fixture
    NEW_TEXT,
    ScriptedModel,
    persona_file,
    proposal_rows,
    scene,
)


def test_memory_hint_edit_keeps_proposal_on_the_same_reply(scene, persona_file, monkeypatch):  # noqa: F811
    from starDiscord.ai_chat import pipeline
    from starDiscord.ai_chat.agent import reply_agent

    async def extracted(*args, **kwargs):
        return True

    monkeypatch.setattr(extraction, "extract", extracted)
    monkeypatch.setattr(notices, "take_notices", lambda user_id, wanted: [notices.TEXTS[k] for k in sorted(wanted)])
    sent = MagicMock(spec=discord.Message, id=next_id(), channel=scene.channel, guild=scene.guild, edit=AsyncMock())
    scene.trigger.reply = AsyncMock(return_value=sent)

    async def go():
        assert await pipeline.handle_message(scene.bot, scene.trigger) is Handling.RESPONDED
        await pipeline.drain_background()

    with reply_agent.override(model=ScriptedModel(NEW_TEXT).model):
        asyncio.run(go())

    call = scene.trigger.reply.await_args
    assert call.kwargs["embed"] is not None and call.kwargs["view"] is not None
    sent.edit.assert_awaited_once()
    # 不帶 embed／view：py-cord 沒收到時保留原本的
    assert set(sent.edit.await_args.kwargs) == {"content", "allowed_mentions"}
    assert notices.TEXTS["memory_hint"] in sent.edit.await_args.kwargs["content"]
    assert [r["status"] for r in proposal_rows(scene.guild.id)] == ["pending"]
