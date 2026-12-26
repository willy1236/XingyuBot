"""成員 @bot 或回覆 bot 時的 AI 回覆流程。判斷順序見任務卡 A-02，改順序等於改產品行為。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Coroutine
from datetime import datetime
from enum import Enum, auto
from functools import partial
from typing import Any

import discord
from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import ModelUnavailableError, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RunUsage, UsageLimits

from sentry_bootstrap import ai_context, ai_entry, capture_exception_safe
from starDiscord.bot import DiscordBot
from starlib.ai_chat import access, log, memory, notices, quota, scheduled, tool_trace
from starlib.ai_chat.model import FailureKind, chat_model, classify_failure

from . import agent, context, off_loop, safety
from .deps import ChatChannel, ChatDeps
from .proposal import ProposalView, proposal_embed

_log = logging.getLogger(__name__)

MESSAGE_LIMIT = 2000
ELLIPSIS = "…"
#: 記憶抽取的逾時秒數；抽取模型（Gemma 4）實測要 18～55 秒以上。執行時讀取，測試會 monkeypatch
EXTRACT_TIMEOUT_SECONDS = 120.0
#: 撞到請求上限但已有提案時的回覆正文
PARTIAL_PROPOSAL = "我只整理好下面提案裡的這幾項，其他的還沒處理；剩下的請再跟我說一次。"

_MENTION = re.compile(r"<(@[!&]?|#)\d+>")
#: 管線開出的背景 task；持有參考避免被 GC，結束時自己移除
_background: set[asyncio.Task] = set()


class Handling(Enum):
    """`handle_message` 對一則訊息做了什麼。"""

    #: 不是給 AI 的訊息，`on_message` 照一般訊息處理
    NOT_MINE = auto()
    #: 歸 AI 但成員看不到任何回應
    SILENT = auto()
    #: 成員看得到回覆或 reaction
    RESPONDED = auto()


@ai_entry
async def handle_message(bot: DiscordBot, message: discord.Message) -> Handling:
    started = time.monotonic()
    guild = message.guild
    channel = message.channel
    author = message.author
    if guild is None or author.bot or message.webhook_id is not None:
        return Handling.NOT_MINE
    if not isinstance(channel, ChatChannel) or not isinstance(author, discord.Member):
        return Handling.NOT_MINE
    assert bot.user is not None

    mentioned = any(u.id == bot.user.id for u in message.mentions)
    # 未開放的伺服器不為了判斷「是不是回覆 bot」去 fetch 訊息；兩種情況結果都是 NOT_MINE
    if (not mentioned and message.reference is None) or not access.guild_enabled(guild.id):
        return Handling.NOT_MINE
    parent = await context.parent_of(message) if message.reference is not None else None
    replied_bot = parent is not None and parent.author.id == bot.user.id
    if not (mentioned or replied_bot):
        return Handling.NOT_MINE

    base_channel_id = channel.parent_id if isinstance(channel, discord.Thread) else channel.id
    if not access.channel_enabled(base_channel_id):
        return Handling.NOT_MINE
    if await off_loop(scheduled.is_scheduled_channel, guild.id, base_channel_id):
        return Handling.SILENT
    if access.user_blocked(author.id):
        return Handling.SILENT
    perms = channel.permissions_for(guild.me)
    can_send = perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages
    # 讀對話紀錄與 reply 都需要 Read Message History
    if not (can_send and perms.read_message_history):
        return Handling.SILENT

    def exchange(outcome, reply: discord.Message | None = None, reply_content: str | None = None) -> log.Exchange:
        # ⏳ 沒有跑模型：請求次數是 0，沒有版本與耗時
        ran = outcome != "limited"
        return log.Exchange(
            guild_id=guild.id,
            channel_id=channel.id,
            kind="reply",
            trigger_message_id=message.id,
            trigger_author_id=author.id,
            trigger_content=message.content,
            trigger_at=message.created_at,
            reply_message_id=reply.id if reply is not None else None,
            reply_content=reply_content,
            outcome=outcome,
            failure_kind=failure_kind,
            sent_requests=deps.sent_requests if ran else 0,
            input_tokens=usage.input_tokens if ran else None,
            output_tokens=usage.output_tokens if ran else None,
            duration_ms=round((time.monotonic() - started) * 1000) if ran else None,
            config_version=deps.config_version if ran else None,
            tool_calls=_tool_calls(messages) or None,
            own_addresses=frozenset(deps.addresses),
            guild_addresses=guild_addresses,
        )

    async def record(entry: log.Exchange) -> None:
        await off_loop(log.record_exchange, entry)
        # 抽取還沒跑完時，抽到的稱呼等它結束後補到這筆紀錄
        if extraction is not None:
            _spawn(_record_addresses(extraction, message.id, deps.addresses))

    prompt = ""
    usage = RunUsage()
    deps = ChatDeps(bot=bot, guild=guild, channel=channel, speaker=author, trigger=message)
    failure_kind: FailureKind | None = None
    messages: list[ModelMessage] = []
    extraction: asyncio.Task[bool] | None = None

    # 一開始就讀：等回覆完才讀，中間被刪掉的稱呼就記不到了。本則訊息的抽取也可能改掉稱呼
    guild_addresses = await off_loop(memory.addresses_in_guild, None, guild.id)
    if own_address := guild_addresses.get(author.id):
        deps.addresses.add(own_address)

    if quota.check(guild.id, author.id) == "limited":
        await record(exchange("limited"))
        return await _react_as_response(message, "⏳")

    # 抽取比主回覆慢得多，回覆不等它；第一次記下時才在抽取完成後編輯回覆補上提示
    # 只有 mention 沒有文字時不可能抽到東西，省一次呼叫
    extraction = (
        _spawn(
            _extract(
                author.id,
                guild.id,
                message.clean_content,
                parent.clean_content if replied_bot and parent else None,
                message.created_at,
                deps.addresses,
            )
        )
        if _MENTION.sub("", message.content).strip()
        else None
    )

    async with channel.typing():
        for attempt in range(2):
            try:
                prompt = await context.build(message, parent)
                model = await off_loop(chat_model)
                # 失敗的 run 沒有 result，經 capture 才拿得到失敗前的 tool 呼叫
                with capture_run_messages() as messages:
                    run_result = await agent.reply_agent.run(
                        prompt,
                        deps=deps,
                        model=model,
                        model_settings=agent.reply_settings(),
                        usage=usage,
                        usage_limits=UsageLimits(request_limit=agent.REQUEST_LIMIT),
                    )
                output = run_result.output
            except ModelUnavailableError as exc:
                # 整輪重跑，記憶、相處方式與頻道內容都重新讀；執行過 tool 就不重跑，免得提案收兩次
                if not attempt and not _tool_calls(messages):
                    await asyncio.sleep(agent.RETRY_DELAY_SECONDS)
                    continue
                output = exc
            except UsageLimitExceeded as exc:
                # 上限擋的是停不下來的 tool 迴圈；已經收集到的提案照樣交給發話者確認
                _log.warning("AI reply hit the request limit", extra={"message_id": message.id}, exc_info=exc)
                # 有部分提案時照常回覆，紀錄仍要看得出撞到上限
                failure_kind = classify_failure(exc)
                output = PARTIAL_PROPOSAL if deps.proposal else exc
            except Exception as exc:
                output = exc
            break

    # 用量在送出回覆之前記：請求已經送到 Google，之後哪一步失敗都要算
    replied = isinstance(output, str)
    await off_loop(_record_usage, guild.id, author.id, deps.model_requests, usage.total_tokens, replied=replied)

    if isinstance(output, BaseException):
        failure_kind = kind = classify_failure(output)
        if isinstance(output, ModelUnavailableError):
            capture_exception_safe(output, tags={"service": "discord", "source": "ai_reply"})
        _log.warning("AI reply failed", extra={"kind": kind, "message_id": message.id}, exc_info=output)
        if kind == "safety":
            # 被擋下的內容不送去抽取記憶
            if extraction is not None:
                extraction.cancel()
                extraction = None
            event = safety.BlockedEvent(
                guild_id=guild.id,
                channel_id=channel.id,
                user_id=author.id,
                kind="reply",
                trigger_message_id=message.id,
                context=prompt,
                detail=str(output),
            )
            await safety.report_blocked(bot, event)
        await record(exchange("safety_blocked" if kind == "safety" else "error"))
        return await _react_as_response(message, "❌")

    notice_texts = await off_loop(notices.take_notices, author.id, {"log_retention", "analysis_retention"})
    content = compose(output, notice_texts)
    items = list(deps.proposal)
    try:
        if items:
            view = ProposalView(bot=bot, user_id=author.id, guild=guild, items=items)
            send = partial(send_reply, message, content, embed=proposal_embed(items), view=view)
            reply = await view.post(send, channel.id)
        else:
            reply = await send_reply(message, content)
    except discord.HTTPException:
        _log.warning("AI reply send failed", extra={"message_id": message.id}, exc_info=True)
        failure_kind = "send_failed"
        await record(exchange("error"))
        return await _react_as_response(message, "❌")
    if extraction is not None:
        _spawn(_add_memory_hint(extraction, author.id, reply, content))

    try:
        await record(exchange("replied", reply, content))
    except Exception:
        # 回覆已經送出；例外往上丟會讓 `on_message` 當成成員沒得到回應
        _log.exception("exchange record failed", extra={"message_id": message.id})
    return Handling.RESPONDED


def _tool_calls(messages: list[ModelMessage]) -> list[tool_trace.ToolCall]:
    """依呼叫順序配對 tool 呼叫與回傳；沒有回傳的呼叫（run 中途失敗）算沒成功。"""
    returns: dict[str, ToolReturnPart | RetryPromptPart] = {
        part.tool_call_id: part
        for message in messages
        for part in message.parts
        if isinstance(part, ToolReturnPart | RetryPromptPart)
    }
    calls: list[tool_trace.ToolCall] = []
    for message in messages:
        for call in message.parts:
            if not isinstance(call, ToolCallPart):
                continue
            part = returns.get(call.tool_call_id)
            if isinstance(part, ToolReturnPart):
                result, ok = part.model_response_str(), part.outcome == "success"
            elif part is None:
                result, ok = "", False
            else:
                content = part.content
                result = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
                ok = False
            calls.append(tool_trace.entry(call.tool_name, call.args, result, ok))
    return calls


def _record_usage(guild_id: int, user_id: int, requests: int, tokens: int, *, replied: bool) -> None:
    """整把 key 的呼叫次數算每一次模型請求，成員與伺服器的呼叫次數只算模型有成功回應的觸發（回覆送不出去也算）。

    寫入失敗只記 log：用量是統計與上限，不該讓回覆或對話紀錄消失。
    """
    try:
        if replied:
            quota.record(guild_id, user_id, tokens, count_call=True)
            requests -= 1  # `count_call=True` 已含一次整把 key 的呼叫
        elif tokens:
            quota.record(guild_id, user_id, tokens, count_call=False)
        if requests > 0:
            quota.record_key_calls(requests)
    except Exception:
        _log.exception("quota record failed", extra={"guild_id": guild_id, "user_id": user_id})


async def _react_as_response(message: discord.Message, emoji: str) -> Handling:
    """以 reaction 回應。觸發訊息可能已刪除，bot 也可能沒有 Add Reactions 權限；加不上只記 log，成員什麼都看不到。"""
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:
        _log.warning("reaction failed", extra={"message_id": message.id}, exc_info=True)
        return Handling.SILENT
    return Handling.RESPONDED


def _spawn[R](coro: Coroutine[Any, Any, R]) -> asyncio.Task[R]:
    async def marked() -> R:
        # 背景 task 丟出的例外沒經過入口，在這裡標記
        with ai_context():
            return await coro

    task = asyncio.create_task(marked())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def drain_background() -> None:
    """等管線開出的背景 task（記憶抽取、補提示）全部結束；測試與關機前用。"""
    # 只等還沒結束的：task 結束到 `discard` 執行之間仍在集合裡，對全部已結束的 task `gather` 不會讓出 loop，
    # 以集合是否為空當結束條件就永遠空轉
    while pending := [task for task in _background if not task.done()]:
        await asyncio.gather(*pending, return_exceptions=True)


async def _extract(
    speaker_id: int,
    guild_id: int,
    text: str,
    replied_bot_text: str | None,
    said_at: datetime,
    addresses_seen: set[str],
) -> bool:
    """失敗或逾時只記 log、當作沒有新記憶：抽取是附帶功能，不影響回覆。"""
    try:
        return await asyncio.wait_for(
            memory.extract(
                speaker_id, guild_id, text, replied_bot_text, said_at=said_at, addresses_seen=addresses_seen
            ),
            EXTRACT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        _log.warning("memory extract timed out", extra={"user_id": speaker_id, "guild_id": guild_id})
    except Exception as exc:
        if isinstance(exc, ModelUnavailableError):
            capture_exception_safe(exc, tags={"service": "discord", "source": "ai_memory"})
        _log.warning("memory extract failed", extra={"user_id": speaker_id, "guild_id": guild_id}, exc_info=True)
    return False


async def _record_addresses(extraction: asyncio.Task[bool], trigger_message_id: int, addresses: set[str]) -> None:
    # 抽取逾時或失敗時 `_extract` 回 False，不丟例外
    await extraction
    if not addresses:
        return
    try:
        await off_loop(log.add_member_addresses, trigger_message_id, sorted(addresses))
    except Exception:
        _log.exception("exchange address record failed", extra={"message_id": trigger_message_id})


async def _add_memory_hint(extraction: asyncio.Task[bool], user_id: int, reply: discord.Message, content: str) -> None:
    """第一次記下記憶時，把提示補在已送出的回覆後面。

    加上提示超過 2000 字時不編輯，也不標記提示已看過，留到下次再附。
    對話紀錄的 `reply_content` 記送出當下的內容，不回寫這裡補上的提示。
    """
    if not await extraction:
        return
    edited = f"{content}\n-# {notices.TEXTS['memory_hint']}"
    if len(edited) > MESSAGE_LIMIT:
        return
    if not await off_loop(notices.take_notices, user_id, {"memory_hint"}):
        return
    try:
        await edit_reply(reply, edited)
    except discord.HTTPException:
        _log.warning("memory hint edit failed", extra={"message_id": reply.id}, exc_info=True)


def compose(text: str, notice_texts: list[str]) -> str:
    """回覆正文加上 `-# ` 小字告知，總長不超過 2000；正文超出時截斷並以「…」結尾。"""
    suffix = "".join(f"\n-# {n}" for n in notice_texts)
    limit = MESSAGE_LIMIT - len(suffix)
    if len(text) > limit:
        text = text[: limit - len(ELLIPSIS)] + ELLIPSIS
    return text + suffix


async def send_reply(
    message: discord.Message,
    content: str,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> discord.Message:
    """AI 送出的訊息一律經這裡或 `edit_reply`：回在觸發訊息上、不 ping 任何人。提案的 embed 與按鈕跟回覆放在同一則訊息。"""
    extra: dict[str, Any] = {}
    if embed is not None:
        extra["embed"] = embed
    if view is not None:
        extra["view"] = view
    return await message.reply(content, mention_author=False, allowed_mentions=discord.AllowedMentions.none(), **extra)


async def edit_reply(reply: discord.Message, content: str) -> None:
    """改寫已送出回覆的文字。`edit` 沒帶 `allowed_mentions` 時 Discord 會重新解析整段 mention。"""
    await reply.edit(content=content, allowed_mentions=discord.AllowedMentions.none())
