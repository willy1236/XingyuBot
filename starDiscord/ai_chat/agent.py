"""回覆成員的 agent。模型在呼叫時經 `chat_model()` 傳入，測試以 `reply_agent.override(model=...)` 替換。"""

from __future__ import annotations

import asyncio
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

from starlib.ai_chat import config_version, member_style, memory, persona
from starlib.ai_chat.model import CHAT_TIMEOUT_SECONDS, MODEL_NAME, model_settings

from . import context, off_loop, tools
from .deps import ChatChannel, ChatDeps
from .tools.mcserver import serves_mcserver

__all__ = [
    "MCSERVER_RULES",
    "NO_MCSERVER_RULE",
    "REQUEST_LIMIT",
    "SETTING_RULES",
    "ChatChannel",
    "ChatDeps",
    "reply_agent",
    "situation",
]

_log = logging.getLogger(__name__)

#: 一次觸發最多送幾次模型請求（tool 輪次加最後的文字）；超過時 run 失敗
REQUEST_LIMIT = 5

#: 模型暫時不可用（503）時，隔這麼久重試一次。執行時讀取，測試會 monkeypatch
RETRY_DELAY_SECONDS = 3.0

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

#: 提供 Minecraft 伺服器查詢與操作的伺服器（`mcserver_guilds`）才附上
MCSERVER_RULES = "\n".join(
    [
        "# Minecraft 伺服器",
        "",
        "- 被問到伺服器開了沒、有誰在線時，一律呼叫 query_mcserver_status 重新查詢，不要沿用對話紀錄裡的狀態。",
        "- 狀態是「啟動中」時（包含程序已在執行、Minecraft 還連不上），告訴對方還在啟動，不要說已經開好。",
        "- 只能查這裡登記的伺服器；被要求查某個 IP 或沒登記的伺服器時，說明只能查已登記的伺服器。",
        "- 啟動、停止、更新用 propose_mcserver_action 提出，要等提出的人按「確認」才會執行，不要說已經開好或關好。",
        "- 同一台要做多件事時（例如更新完再開），依成員要的順序逐一呼叫，每件一個呼叫。",
        "- 自動啟動、自動重啟與自動重啟次數上限用 propose_mcserver_settings 提出；"
        "其他實例設定（啟動指令、停止指令、工作目錄、環境變數、RCON 等）不能用對話改，被要求時直接說明，不要提出。",
    ]
)
#: 其他伺服器附上這一句，模型被問到時照實說，不猜狀態
NO_MCSERVER_RULE = (
    "# Minecraft 伺服器\n\n- 這裡沒有提供 Minecraft 伺服器的查詢與操作；被問到時照實說，不要猜或編造任何伺服器狀態。"
)


def _collect_tools() -> list[Tool[ChatDeps]]:
    collected: list[Tool[ChatDeps]] = []
    for info in pkgutil.iter_modules(tools.__path__):
        module = importlib.import_module(f"{tools.__name__}.{info.name}")
        collected.extend(getattr(module, "TOOLS", []))
    return collected


class _ModelRequests(AbstractCapability[ChatDeps]):
    """計入整把 key 的模型請求數，並在模型暫時不可用（503）時重送一次。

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
        if not isinstance(error, ModelUnavailableError):
            raise error
        ctx.deps.model_requests -= 1
        if ctx.deps.retried_unavailable:
            raise error
        ctx.deps.retried_unavailable = True
        await asyncio.sleep(RETRY_DELAY_SECONDS)
        # 重送的內容含第一次讀到的記憶與相處方式：等待期間成員改了就放棄
        if await off_loop(_member_state, ctx.deps.speaker.id, ctx.deps.guild.id) != ctx.deps.member_state:
            raise error
        # 只重送這一個請求：重跑整個 run 會讓 tool 做過的事（例如收集提案）再做一次。
        # `wrap_model_request` 的 handler 只能呼叫一次，所以直接呼叫模型
        ctx.deps.model_requests += 1
        ctx.deps.sent_requests += 1
        try:
            return await request_context.model.request(
                request_context.messages, request_context.model_settings, request_context.model_request_parameters
            )
        except ModelUnavailableError:
            ctx.deps.model_requests -= 1
            raise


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
            "SUPPLEMENT_HEADING": persona.SUPPLEMENT_HEADING,
            "SUPPLEMENT_PREAMBLE": persona.SUPPLEMENT_PREAMBLE,
        },
        "member_style_framing": {
            "HEADING": member_style.HEADING,
            "INTRO": member_style.INTRO,
            "RULES": member_style.RULES,
            "TONE_SENTENCES": member_style.TONE_SENTENCES,
        },
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.function_schema.json_schema}
            for t in sorted(_TOOLS, key=lambda t: t.name)
        ],
        "model": MODEL_NAME,
        "safety": model_settings().get("google_safety_settings"),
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


def _member_state(user_id: int, guild_id: int) -> tuple[bool, memory.StyleSection | None]:
    """記憶開關與要放進 prompt 的相處方式。查 DB。"""
    return memory.is_disabled(user_id), memory.style_for(user_id, guild_id)


@reply_agent.instructions
async def _instructions(ctx: RunContext[ChatDeps]) -> str:
    deps = ctx.deps
    # 情境說明放在記憶之前：記憶講的是「這位成員」，要先說清楚成員是誰
    # system_prompt 會查伺服器的補充說明（DB），放 thread
    prompt = await off_loop(persona.system_prompt, deps.guild.id)
    serves = serves_mcserver(deps.guild.id)
    supplement = prompt.supplement if isinstance(prompt, persona.SystemPrompt) else None
    deps.config_version = await off_loop(_register_version, supplement, serves)
    parts = [prompt, situation(deps), SETTING_RULES, MCSERVER_RULES if serves else NO_MCSERVER_RULE]
    remembered = await off_loop(memory.context_for, deps.speaker.id, deps.guild.id)
    if remembered:
        parts.append(remembered)
    state = await off_loop(_member_state, deps.speaker.id, deps.guild.id)
    if deps.member_state is None:
        deps.member_state = state
    _, style = state
    if style:
        parts.append(style)
        if style.address:
            deps.addresses.add(style.address)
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
            f"- 你要回覆標有「【觸發訊息】」的那一則，對象是「{speaker.display_name}」（ID {speaker.id}）。",
            f"- 「{context.CONVERSATION_HEADING.lstrip('# ')}」是你們正在進行的對話，觸發訊息是它的最新一句。"
            "接著前文理解對方的意思：省略的主詞、「那這個呢」「剛剛那個」都指前文提過的事，"
            "不要要求對方重講前文已經說過的內容。",
            f"- 「{context.CHANNEL_HEADING.lstrip('# ')}」是頻道裡的其他對話，對方提到時拿來參考，但不要主動回應那些人。",
            "- 直接輸出要送出的訊息內容，不要加「[名稱 (ID)]」這類前綴。",
        ]
    )
