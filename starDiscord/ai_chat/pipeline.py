"""成員 @bot 或回覆 bot 時的 AI 回覆流程。判斷順序見任務卡 A-02，改順序等於改產品行為。"""

from __future__ import annotations

import asyncio
import logging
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

    async with channel.typing():
        prompt = await context.build(message)
        model = await off_loop(chat_model)
        deps = ChatDeps(bot=bot, guild=guild, channel=channel, speaker=author, trigger=message)
        run_result, extracted = await asyncio.gather(
            reply_agent.run(prompt, deps=deps, model=model, model_settings=model_settings()),
            memory.extract(author.id, guild.id, message.content, parent.content if replied_bot and parent else None),
            return_exceptions=True,
        )

    if isinstance(extracted, BaseException):
        _log.warning("memory extract failed", exc_info=extracted)
        extracted = False

    if isinstance(run_result, BaseException):
        if isinstance(run_result, asyncio.CancelledError):
            raise run_result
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

    wanted: set[notices.NoticeKind] = {"log_retention", *(("memory_hint",) if extracted else ())}
    notice_texts = await off_loop(notices.take_notices, author.id, wanted)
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

    await off_loop(quota.record, guild.id, author.id, run_result.usage.total_tokens, count_call=True)
    await off_loop(log.record_exchange, exchange("replied", reply, content))
    return True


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
