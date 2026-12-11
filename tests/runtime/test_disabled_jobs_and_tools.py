"""T-03 驗收：缺憑證時，排程任務不登記、AI 對話不把用不了的工具與選項交給模型。

排程看 `task` cog 的 `on_ready` 向排程器登記了哪些 job；AI 工具看跑一輪真的 `reply_agent` 時，模型收到的工具清單與
instructions（同 tests/ai_chat 的 FunctionModel 做法）。每條都先在憑證齊全的 runtime 量一次基準，確認齊全時行為不變，
再換成缺憑證的資料庫重新初始化比較。

不在這裡：`task.py` 動態加入的 YouTube job（要跑完整個 youtube_video 流程，見報告）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

import discord
import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from starlib.database import APIType
from tests.ai_chat.conftest import _isolate_later_seams, _isolate_memory  # noqa: F401  (autouse fixture)
from tests.ai_chat.fakes import make_bot, make_channel, make_guild, make_member, make_message
from tests.runtime.feature_env import Missing

# ── 排程 ──────────────────────────────────────────────────

#: 地震、天氣、天氣警特報，都要 CWA 憑證
CWA_JOBS = {"earthquake_check", "weather_check", "weather_warning_check", "forecast_update"}


def registered_job_ids(monkeypatch) -> set[str]:
    from starDiscord.cmds import task as task_module

    monkeypatch.setattr(task_module, "debug_mode", False)  # debug_mode 時排程本來就不登記
    bot = MagicMock()
    asyncio.run(task_module.task(bot).on_ready())
    return {call.kwargs["id"] for call in bot.scheduler.add_job.call_args_list if "id" in call.kwargs}


def test_cwa_jobs_are_not_registered_without_cwa_credential_and_the_others_are_unchanged(start, monkeypatch):
    complete = registered_job_ids(monkeypatch)
    assert CWA_JOBS <= complete, "憑證齊全時地震、天氣、天氣警特報排程照常登記"

    start(Missing(APIType.CWA))

    assert registered_job_ids(monkeypatch) == complete - CWA_JOBS


# ── AI 對話 ──────────────────────────────────────────────

MC_TOOLS = {"query_mcserver_status", "propose_mcserver_action", "propose_mcserver_settings"}
COMMUNITY_TOOL = "propose_community_notify"


@pytest.fixture(autouse=True)
def fixed_persona(monkeypatch):
    from starlib.ai_chat import persona

    monkeypatch.setattr(persona, "system_prompt", lambda guild_id: "PERSONA")


@contextmanager
def _in_mcserver_guilds(guild_id: int) -> Iterator[None]:
    from starlib.instance import mcserver_guilds

    mcserver_guilds.append(guild_id)
    try:
        yield
    finally:
        mcserver_guilds.remove(guild_id)


def offered_to_model(*, mcserver_guild: bool = True) -> tuple[dict, str]:
    """在（或不在）開放 Minecraft 功能的伺服器跟 AI 對話一輪；回傳模型收到的工具 {名稱: 定義} 與 instructions。"""
    from starDiscord.ai_chat.agent import ChatDeps, reply_agent

    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    speaker = make_member(guild)
    speaker.guild_permissions = discord.Permissions.all()
    deps = ChatDeps(
        bot=bot,
        guild=guild,
        channel=channel,
        speaker=speaker,
        trigger=make_message(channel, speaker, "你好", mentions=[bot.user]),
    )
    seen: dict = {}

    def respond(messages, info):
        seen["tools"] = {tool.name: tool for tool in info.function_tools}
        seen["instructions"] = info.instructions or ""
        return ModelResponse(parts=[TextPart("好")])

    with reply_agent.override(model=FunctionModel(respond)):
        if mcserver_guild:
            with _in_mcserver_guilds(guild.id):
                asyncio.run(reply_agent.run("對話", deps=deps))
        else:
            asyncio.run(reply_agent.run("對話", deps=deps))
    return seen["tools"], seen["instructions"]


def platforms(tools: dict) -> set[str]:
    return set(tools[COMMUNITY_TOOL].parameters_json_schema["properties"]["platform"]["enum"])


def test_minecraft_tools_and_prompt_are_withheld_without_mcsmanager_credential(start):
    from starDiscord.ai_chat.agent import MCSERVER_RULES

    tools, instructions = offered_to_model()
    assert MC_TOOLS <= set(tools) and MCSERVER_RULES in instructions, "憑證齊全時照常提供"

    start(Missing(APIType.MCSMANAGER))
    tools, instructions = offered_to_model()

    assert not MC_TOOLS & set(tools)
    assert MCSERVER_RULES not in instructions


def test_community_tool_drops_only_the_platform_without_credentials(start):
    tools, _ = offered_to_model(mcserver_guild=False)
    assert platforms(tools) == {"twitch", "youtube", "twitter"}, "憑證齊全時三個平台都可選"

    start(Missing(APIType.Twitch))
    tools, _ = offered_to_model(mcserver_guild=False)

    assert platforms(tools) == {"youtube", "twitter"}


def test_community_tool_is_withheld_when_no_platform_is_configured(start):
    # 各平台查帳號用的 client：Twitch（tw_api）、YouTube（google_api、yt_push）、Twitter（cli_api，用 Rettiwt 憑證）
    start(
        Missing(APIType.Twitch),
        Missing(APIType.Rettiwt),
        Missing(APIType.Google, 1),
        Missing(APIType.Google, 4),
    )

    tools, _ = offered_to_model(mcserver_guild=False)

    assert COMMUNITY_TOOL not in tools
