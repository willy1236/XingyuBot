"""回覆成員的 agent。模型在呼叫時經 `chat_model()` 傳入，測試以 `reply_agent.override(model=...)` 替換。"""

from __future__ import annotations

import importlib
import pkgutil

import discord
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability, RaiseContentFilterError
from pydantic_ai.models import ModelRequestContext

from starlib.ai_chat import memory, persona

from . import off_loop, tools
from .deps import ChatChannel, ChatDeps

__all__ = ["SETTING_RULES", "ChatChannel", "ChatDeps", "reply_agent", "situation"]

#: 用對話改設定時給模型的規則。跟 propose 系列 tool 同版本，不放在不進 repo 的 persona.md
SETTING_RULES = "\n".join(
    [
        "# 修改伺服器設定",
        "",
        "- 成員要你修改這個伺服器的設定時，一律用名稱以 propose 開頭的工具提出變更；"
        "變更要等提出的人按下提案上的「確認」才會生效，不要說已經改好了。",
        "- 不確定要改成什麼時，先問清楚，不要猜著提出。",
        "- 成員一次要改多項時，在同一次回應裡一起呼叫工具，每項一個呼叫，不要一次只提一項。",
        "- 工具回覆發話者沒有某項權限時，告訴對方這項變更需要那個權限（例如 Manage Server），不要換個方式再提一次。",
        "- 工具因為其他原因沒有加入提案時，照工具給的原因向對方說明。",
    ]
)


def _collect_tools() -> list[Tool[ChatDeps]]:
    collected: list[Tool[ChatDeps]] = []
    for info in pkgutil.iter_modules(tools.__path__):
        module = importlib.import_module(f"{tools.__name__}.{info.name}")
        collected.extend(getattr(module, "TOOLS", []))
    return collected


class _CountRequests(AbstractCapability[ChatDeps]):
    """`RunUsage.requests` 只算有回應的請求；Google 的每日次數連 429、500、被擋的都算，所以在送出前計數。"""

    async def before_model_request(
        self, ctx: RunContext[ChatDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        ctx.deps.model_requests += 1
        return request_context


# retries output=0：空回應不再打第二次模型，直接當失敗（驗收條件「不重試」）
# RaiseContentFilterError：safety 在已產出部分文字後才觸發時，也丟例外，不把半截文字回出去
reply_agent = Agent(
    None,
    deps_type=ChatDeps,
    output_type=str,
    tools=_collect_tools(),
    retries={"output": 0},
    capabilities=[RaiseContentFilterError(), _CountRequests()],
)


@reply_agent.instructions
async def _instructions(ctx: RunContext[ChatDeps]) -> str:
    deps = ctx.deps
    # 情境說明放在記憶之前：記憶講的是「這位成員」，要先說清楚成員是誰
    # system_prompt 會查伺服器的補充說明（DB），放 thread
    parts = [await off_loop(persona.system_prompt, deps.guild.id), situation(deps), SETTING_RULES]
    remembered = await off_loop(memory.context_for, deps.speaker.id, deps.guild.id)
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
