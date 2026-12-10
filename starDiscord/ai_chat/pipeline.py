"""成員 @bot 或回覆 bot 時的 AI 回覆流程。判斷順序見任務卡 A-02，改順序等於改產品行為。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Coroutine
from typing import Any

import discord

from starDiscord.bot import DiscordBot
from starlib.ai_chat import access, log, memory, notices, proposals, quota, scheduled
from starlib.ai_chat.model import chat_model, classify_failure, model_settings

from . import context, off_loop, safety
from .agent import ChatChannel, ChatDeps, reply_agent
from .proposal import ProposalView, item_record, proposal_embed

_log = logging.getLogger(__name__)

MESSAGE_LIMIT = 2000
ELLIPSIS = "…"
#: 記憶抽取的逾時秒數；抽取模型（Gemma 4）實測要 18～55 秒以上。執行時讀取，測試會 monkeypatch
EXTRACT_TIMEOUT_SECONDS = 120.0

_MENTION = re.compile(r"<(@[!&]?|#)\d+>")
#: 管線開出的背景 task；持有參考避免被 GC，結束時自己移除
_background: set[asyncio.Task] = set()


async def handle_message(bot: DiscordBot, message: discord.Message) -> bool:
    """回傳 True 表示這則訊息歸 AI 處理（`on_message` 不再出介紹 embed），不代表一定有回覆。"""
    guild = message.guild
    channel = message.channel
    author = message.author
    if guild is None or author.bot or message.webhook_id is not None:
        return False
    if not isinstance(channel, ChatChannel) or not isinstance(author, discord.Member):
        return False
    assert bot.user is not None

    mentioned = any(u.id == bot.user.id for u in message.mentions)
    # 未開放的伺服器不為了判斷「是不是回覆 bot」去 fetch 訊息；兩種情況結果都是 False
    if not mentioned and (message.reference is None or not access.guild_enabled(guild.id)):
        return False
    parent = await context.parent_of(message) if message.reference is not None else None
    replied_bot = parent is not None and parent.author.id == bot.user.id
    if not (mentioned or replied_bot):
        return False

    base_channel_id = channel.parent_id if isinstance(channel, discord.Thread) else channel.id
    if not access.guild_enabled(guild.id) or not access.channel_enabled(base_channel_id):
        return False
    if await off_loop(scheduled.is_scheduled_channel, guild.id, base_channel_id):
        return True
    if access.user_blocked(author.id):
        return True
    perms = channel.permissions_for(guild.me)
    if not (perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages):
        return True

    def exchange(outcome, reply: discord.Message | None = None, reply_content: str | None = None) -> log.Exchange:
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
        )

    if quota.check(guild.id, author.id) == "limited":
        await message.add_reaction("⏳")
        await off_loop(log.record_exchange, exchange("limited"))
        return True

    # 抽取比主回覆慢得多，回覆不等它；第一次記下時才在抽取完成後編輯回覆補上提示
    # 只有 mention 沒有文字時不可能抽到東西，省一次呼叫
    extraction = (
        _spawn(
            _extract(
                author.id, guild.id, message.clean_content, parent.clean_content if replied_bot and parent else None
            )
        )
        if _MENTION.sub("", message.content).strip()
        else None
    )

    async with channel.typing():
        prompt = await context.build(message)
        model = await off_loop(chat_model)
        deps = ChatDeps(bot=bot, guild=guild, channel=channel, speaker=author, trigger=message)
        try:
            run_result = await reply_agent.run(prompt, deps=deps, model=model, model_settings=model_settings())
        except Exception as exc:
            run_result = exc

    if isinstance(run_result, BaseException):
        kind = classify_failure(run_result)
        _log.warning("AI reply failed", extra={"kind": kind, "message_id": message.id}, exc_info=run_result)
        await message.add_reaction("❌")
        if kind == "safety":
            event = safety.BlockedEvent(
                guild_id=guild.id,
                channel_id=channel.id,
                user_id=author.id,
                kind="reply",
                trigger_message_id=message.id,
                context=prompt,
                detail=str(run_result),
            )
            await safety.report_blocked(bot, event)
        await off_loop(log.record_exchange, exchange("safety_blocked" if kind == "safety" else "error"))
        return True

    notice_texts = await off_loop(notices.take_notices, author.id, {"log_retention"})
    content = compose(run_result.output, notice_texts)
    if deps.proposal:
        items = list(deps.proposal)
        view = ProposalView(user_id=author.id, guild=guild, items=items)
        reply = await send_reply(message, content, embed=proposal_embed(items), view=view)
        try:
            records = [item_record(item) for item in items]
            await off_loop(proposals.record_pending, guild.id, channel.id, author.id, reply.id, records)
        except Exception:
            # 紀錄失敗不影響提案本身；View 更新時找不到列只是沒有寫入
            _log.exception("ai_proposal insert failed")
    else:
        reply = await send_reply(message, content)
    if extraction is not None:
        _spawn(_add_memory_hint(extraction, author.id, reply, content))

    await off_loop(quota.record, guild.id, author.id, run_result.usage.total_tokens, count_call=True)
    await off_loop(log.record_exchange, exchange("replied", reply, content))
    return True


def _spawn[R](coro: Coroutine[Any, Any, R]) -> asyncio.Task[R]:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def drain_background() -> None:
    """等管線開出的背景 task（記憶抽取、補提示）全部結束；測試與關機前用。"""
    while _background:
        await asyncio.gather(*_background, return_exceptions=True)


async def _extract(speaker_id: int, guild_id: int, text: str, replied_bot_text: str | None) -> bool:
    """失敗或逾時只記 log、當作沒有新記憶：抽取是附帶功能，不影響回覆。"""
    try:
        return await asyncio.wait_for(
            memory.extract(speaker_id, guild_id, text, replied_bot_text), EXTRACT_TIMEOUT_SECONDS
        )
    except TimeoutError:
        _log.warning("memory extract timed out", extra={"user_id": speaker_id, "guild_id": guild_id})
    except Exception:
        _log.warning("memory extract failed", extra={"user_id": speaker_id, "guild_id": guild_id}, exc_info=True)
    return False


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
        await reply.edit(content=edited)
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
    """AI 送出的訊息一律經這裡：回在觸發訊息上、不 ping 任何人。提案的 embed 與按鈕跟回覆放在同一則訊息。"""
    extra: dict[str, Any] = {}
    if embed is not None:
        extra["embed"] = embed
    if view is not None:
        extra["view"] = view
    return await message.reply(content, mention_author=False, allowed_mentions=discord.AllowedMentions.none(), **extra)
