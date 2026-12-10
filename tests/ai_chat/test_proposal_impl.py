"""A-07 實作細節：tool 的收集順序、改設定規則在 instructions 裡、截止計時自己觸發失效、已存在種類的中文名稱。"""

from __future__ import annotations

import asyncio
import importlib
import sys
from unittest.mock import MagicMock

import discord
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from tests.ai_chat.fakes import make_bot, make_channel, make_guild, make_member, make_message
from tests.ai_chat.test_proposal import Harness, fake_change, proposal_rows, scene  # noqa: F401  fixture


def test_tool_registered_even_when_tool_module_is_imported_first(monkeypatch):
    """tool 模組先被 import 時，`agent.py` 收集 tools 不能拿到半成品模組。結束時 monkeypatch 還原原本的模組。"""
    import starDiscord.ai_chat as package
    import starDiscord.ai_chat.agent
    import starDiscord.ai_chat.tools as tools_package
    import starDiscord.ai_chat.tools.persona  # noqa: F401  先載入，monkeypatch 才有原本的模組可還原

    for name in ("starDiscord.ai_chat.agent", "starDiscord.ai_chat.tools.persona"):
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delattr(package, "agent")
    monkeypatch.delattr(tools_package, "persona")

    importlib.import_module("starDiscord.ai_chat.tools.persona")
    agent = importlib.import_module("starDiscord.ai_chat.agent")

    assert "propose_persona" in agent.reply_agent._function_toolset.tools


def test_instructions_include_setting_rules(monkeypatch):
    from starDiscord.ai_chat.agent import SETTING_RULES, ChatDeps, reply_agent
    from starlib.ai_chat import persona

    monkeypatch.setattr(persona, "system_prompt", lambda guild_id: "PERSONA")
    seen: list[str] = []

    def fn(messages, info):
        seen.append(info.instructions or "")
        return ModelResponse(parts=[TextPart("ok")])

    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    speaker = make_member(guild)
    deps = ChatDeps(
        bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=make_message(channel, speaker, "hi")
    )
    with reply_agent.override(model=FunctionModel(fn)):
        asyncio.run(reply_agent.run("對話", deps=deps))

    assert SETTING_RULES in seen[0]
    assert "propose" in SETTING_RULES


def test_deadline_task_expires_without_clicks(scene, monkeypatch):  # noqa: F811
    from starDiscord.ai_chat import proposal

    monkeypatch.setattr(proposal, "EXPIRE_SECONDS", 0.05)
    item = fake_change()
    h = Harness(scene, [item])

    async def go():
        await h.build()
        await asyncio.sleep(0.3)

    asyncio.run(go())

    assert "已失效" in h.final_text()
    assert h.buttons_disabled()
    assert [r["status"] for r in proposal_rows(h.message)] == ["expired"]


def test_confirm_stops_the_deadline_task(scene, monkeypatch):  # noqa: F811
    from starDiscord.ai_chat import proposal

    monkeypatch.setattr(proposal, "EXPIRE_SECONDS", 0.2)
    h = Harness(scene, [fake_change()])

    async def go():
        await h.press("確認", scene.speaker)
        await asyncio.sleep(0.4)

    asyncio.run(go())

    assert "已失效" not in h.final_text()
    assert [r["status"] for r in proposal_rows(h.message)] == ["applied"]


def test_deleted_proposal_message_still_records_result(scene):  # noqa: F811
    item = fake_change()
    h = Harness(scene, [item])
    h.message.edit.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")

    asyncio.run(h.press("確認", scene.speaker))

    assert item.applied == [scene.guild]
    assert [r["status"] for r in proposal_rows(h.message)] == ["applied"]


def test_setting_exists_lists_kind_names(scene):  # noqa: F811
    from starDiscord.setting_changes.errors import SettingExists

    h = Harness(scene, [fake_change(before=None, error=SettingExists({"value": "x"}, existing=["community:2"]))])

    asyncio.run(h.press("確認", scene.speaker))

    assert "已存在：YouTube" in h.final_text()
