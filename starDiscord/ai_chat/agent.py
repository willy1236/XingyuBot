"""回覆成員的 agent。模型在呼叫時經 `chat_model()` 傳入，測試以 `reply_agent.override(model=...)` 替換。"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from functools import cache
from typing import Any

import discord
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability, RaiseContentFilterError
from pydantic_ai.exceptions import ModelUnavailableError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.google import GoogleModelSettings

from starlib.ai_chat import config_version, memory, persona, prompt
from starlib.ai_chat.model import CHAT_TIMEOUT_SECONDS, MODEL_NAME, model_settings

from . import context, off_loop, tools
from .deps import ChatChannel, ChatDeps
from .tools import SETTING_RULES
from .tools.mcserver import MCSERVER_RULES, NO_MCSERVER_RULE, serves_mcserver

__all__ = [
    "MCSERVER_RULES",
    "NO_MCSERVER_RULE",
    "REQUEST_LIMIT",
    "SETTING_RULES",
    "ChatChannel",
    "ChatDeps",
    "gather",
    "reply_agent",
]

_log = logging.getLogger(__name__)

#: 一次觸發最多送幾次模型請求（tool 輪次加最後的文字）；超過時 run 失敗
REQUEST_LIMIT = 5

#: 模型暫時不可用（503）時，隔這麼久整輪重跑一次。執行時讀取，測試會 monkeypatch
RETRY_DELAY_SECONDS = 3.0


def reply_settings() -> GoogleModelSettings:
    """主回覆的模型設定。思考只開在主回覆；沒有另設輸出上限（模型上限 65536），思考不會擠掉回覆。"""
    return model_settings() | {"google_thinking_config": {"thinking_level": "MEDIUM"}}


def _collect_tools() -> list[Tool[ChatDeps]]:
    collected: list[Tool[ChatDeps]] = []
    for info in pkgutil.iter_modules(tools.__path__):
        module = importlib.import_module(f"{tools.__name__}.{info.name}")
        collected.extend(getattr(module, "TOOLS", []))
    return collected


class _ModelRequests(AbstractCapability[ChatDeps]):
    """計入整把 key 的模型請求數。

    `RunUsage.requests` 只算有回應的請求；Google 的每日次數連 429、500、被擋的都算，所以在送出前計數。
    503 不算進 Google 的每日次數，扣回來。
    """

    async def before_model_request(
        self, ctx: RunContext[ChatDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        ctx.deps.model_requests += 1
        ctx.deps.sent_requests += 1
        return request_context

    async def on_model_request_error(
        self, ctx: RunContext[ChatDeps], *, request_context: ModelRequestContext, error: Exception
    ) -> ModelResponse:
        if isinstance(error, ModelUnavailableError):
            ctx.deps.model_requests -= 1
        raise error


_TOOLS = _collect_tools()

# retries output=0：空回應不再打第二次模型，直接當失敗（驗收條件「不重試」）
# RaiseContentFilterError：safety 在已產出部分文字後才觸發時，也丟例外，不把半截文字回出去
reply_agent = Agent(
    None,
    deps_type=ChatDeps,
    output_type=str,
    tools=_TOOLS,
    retries={"output": 0},
    capabilities=[RaiseContentFilterError(), _ModelRequests()],
)


@cache
def config_base() -> dict[str, Any]:
    """全域設定版本的內容：與伺服器無關，行程內只組一次。讀 persona.md，放 thread。"""
    return {
        "persona": persona.shared_persona(),
        "rules": {
            "SETTING_RULES": SETTING_RULES,
            "MCSERVER_RULES": MCSERVER_RULES,
            "NO_MCSERVER_RULE": NO_MCSERVER_RULE,
        },
        "supplement_framing": {
            "SUPPLEMENT_HEADING": prompt.SUPPLEMENT_HEADING,
            "SUPPLEMENT_PREAMBLE": prompt.SUPPLEMENT_PREAMBLE,
        },
        "member_style_framing": {
            "HEADING": prompt.HEADING,
            "INTRO": prompt.INTRO,
            "RULES": prompt.RULES,
            "TONE_SENTENCES": prompt.TONE_SENTENCES,
        },
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.function_schema.json_schema}
            for t in sorted(_TOOLS, key=lambda t: t.name)
        ],
        "model": MODEL_NAME,
        "safety": reply_settings().get("google_safety_settings"),
        "thinking": reply_settings().get("google_thinking_config"),
        "chat_timeout": CHAT_TIMEOUT_SECONDS,
        "request_limit": REQUEST_LIMIT,
    }


def _register_version(supplement: str | None, serves: bool) -> str | None:
    """版本只供事後分析，算不出來不能擋住回覆。"""
    try:
        return config_version.register(config_base(), supplement, serves)
    except Exception:
        _log.exception("config version unavailable")
        return None


async def gather(deps: ChatDeps, parent: discord.Message | None) -> str:
    """每次嘗試拿一次的資料：伺服器補充說明、設定版本與頻道對話；回傳送給模型的對話文字。

    成員資料不在這裡拿：instructions 每次模型請求重讀，中途刪除或關閉記憶，下一次請求就不再送出。
    """
    guild_id = deps.guild.id
    deps.supplement = await off_loop(persona.get_supplement, guild_id) or None
    deps.config_version = await off_loop(_register_version, deps.supplement, serves_mcserver(guild_id))
    return await context.build(deps.trigger, parent)


@reply_agent.instructions
async def _instructions(ctx: RunContext[ChatDeps]) -> str:
    deps = ctx.deps
    profile = await off_loop(memory.read, deps.speaker.id, deps.guild.id, memory.Use.REPLY)
    assert profile is not None
    if profile.style.address:
        deps.addresses.add(profile.style.address)
    return prompt.system_prompt(
        await off_loop(persona.shared_persona),
        deps.supplement,
        _situation(deps),
        tools.rules(deps.guild.id),
        profile.facts,
        profile.style,
    )


def _situation(deps: ChatDeps) -> prompt.Situation:
    channel = deps.channel
    if isinstance(channel, discord.Thread):
        parent = channel.parent
        channel_name, thread_name = (parent.name if parent else ""), channel.name
    else:
        channel_name, thread_name = channel.name, None
    me = deps.guild.me
    speaker = deps.speaker
    return prompt.Situation(
        deps.guild.name, channel_name, thread_name, me.display_name, me.id, speaker.display_name, speaker.id
    )
