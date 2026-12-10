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
    # 情境說明放在記憶之前：記憶講的是「這位成員」，要先說清楚成員是誰
    # system_prompt 會查伺服器的補充說明（DB），放 thread
    parts = [await off_loop(persona.system_prompt, deps.guild.id), situation(deps)]
    remembered = await off_loop(memory.context_for, deps.speaker.id, deps.guild.id, proactive=False)
    if remembered:
        parts.append(remembered)
    return "\n\n".join(parts)


def situation(deps: ChatDeps) -> str:
    """告訴模型它在哪裡、以哪個帳號發言、該回覆誰。

    實測時只給 persona 與對話紀錄，模型認不出 bot 帳號就是自己，還會去接頻道裡別人的話。
    ID 寫成文字，不受 Gemini 數字精度影響。
    """
    channel = deps.channel
    if isinstance(channel, discord.Thread):
        parent = channel.parent
        where = f"頻道「#{parent.name}」裡的討論串「{channel.name}」" if parent else f"討論串「{channel.name}」"
    else:
        where = f"頻道「#{channel.name}」"
    me = deps.guild.me
    speaker = deps.speaker
    return "\n".join(
        [
            "# 目前的對話情境",
            "",
            f"- 你在 Discord 伺服器「{deps.guild.name}」的{where}，"
            f"以帳號「{me.display_name}」（ID {me.id}）發言。"
            "對話紀錄裡標成這個帳號的訊息，是你自己說過的話。",
            f"- 只回覆標有「【觸發訊息】」的那一則，對象是「{speaker.display_name}」（ID {speaker.id}）。"
            "其他訊息只是背景，不要回應其他人的話。",
            "- 直接輸出要送出的訊息內容，不要加「[名稱 (ID)]」這類前綴。",
        ]
    )
