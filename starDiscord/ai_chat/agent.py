"""回覆成員的 agent。模型在呼叫時經 `chat_model()` 傳入，測試以 `reply_agent.override(model=...)` 替換。"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass

import discord
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.capabilities import RaiseContentFilterError

from starDiscord.bot import DiscordBot
from starlib.ai_chat import memory, persona

from . import off_loop, tools

#: 會收到成員訊息的頻道：文字頻道、語音與舞台頻道的文字聊天、討論串（含論壇貼文）
ChatChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread


@dataclass
class ChatDeps:
    bot: DiscordBot
    guild: discord.Guild
    channel: ChatChannel
    speaker: discord.Member
    trigger: discord.Message


def _collect_tools() -> list[Tool[ChatDeps]]:
    collected: list[Tool[ChatDeps]] = []
    for info in pkgutil.iter_modules(tools.__path__):
        module = importlib.import_module(f"{tools.__name__}.{info.name}")
        collected.extend(getattr(module, "TOOLS", []))
    return collected


# retries output=0：空回應不再打第二次模型，直接當失敗（驗收條件「不重試」）
# RaiseContentFilterError：safety 在已產出部分文字後才觸發時，也丟例外，不把半截文字回出去
reply_agent = Agent(
    None,
    deps_type=ChatDeps,
    output_type=str,
    tools=_collect_tools(),
    retries={"output": 0},
    capabilities=[RaiseContentFilterError()],
)


@reply_agent.instructions
async def _instructions(ctx: RunContext[ChatDeps]) -> str:
    deps = ctx.deps
    parts = [persona.system_prompt(deps.guild.id)]
    remembered = await off_loop(memory.context_for, deps.speaker.id, deps.guild.id, proactive=False)
    if remembered:
        parts.append(remembered)
    return "\n\n".join(parts)
