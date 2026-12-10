"""被 safety 擋下的對話：寫成可疑事件並通知 `ERROR_REPORT` 回報頻道。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord

from starlib import BotEmbed
from starlib.ai_chat import safety_events
from starlib.ai_chat.model import failure_reason
from starlib.ai_chat.safety_events import BlockedEvent
from starlib.instance import error_report

from . import off_loop

if TYPE_CHECKING:
    from starDiscord.bot import DiscordBot

__all__ = ["BlockedEvent", "notice_embed", "report_blocked"]

_log = logging.getLogger(__name__)

#: 通知附上的對話內容長度（取最後這麼多字）
CONTEXT_TAIL = 500


async def report_blocked(bot: DiscordBot, event: BlockedEvent) -> None:
    """先寫事件再送通知；兩步各自失敗都只記 log，不往外丟，管線之後還要寫對話紀錄。"""
    event_id: int | None = None
    try:
        event_id = await off_loop(safety_events.record, event)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("AI safety event record failed", extra={"trigger_message_id": event.trigger_message_id})

    channel = bot._report_channel(error_report, "AI 可疑事件")
    if channel is None:
        return
    try:
        await channel.send(embed=notice_embed(bot, event, event_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("AI safety event notice failed", extra={"trigger_message_id": event.trigger_message_id})


def message_url(event: BlockedEvent) -> str:
    return f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.trigger_message_id}"


def notice_embed(bot: DiscordBot, event: BlockedEvent, event_id: int | None) -> discord.Embed:
    """回報頻道看到的通知；要改通知帶哪些內容只改這裡。"""
    guild = bot.get_guild(event.guild_id)
    guild_name = guild.name if isinstance(guild, discord.Guild) else "（bot 不在該伺服器）"
    member = "主動插話" if event.user_id is None else f"<@{event.user_id}>\n{event.user_id}"
    context = event.context if len(event.context) <= CONTEXT_TAIL else "…" + event.context[-CONTEXT_TAIL:]

    embed = BotEmbed.general(
        name="AI 可疑事件", title="⚠️ 對話被 safety 擋下", description=f"[觸發訊息]({message_url(event)})"
    )
    embed.add_field(name="伺服器", value=f"{guild_name}\n{event.guild_id}", inline=True)
    embed.add_field(name="頻道", value=f"<#{event.channel_id}>\n{event.channel_id}", inline=True)
    embed.add_field(name="成員", value=member, inline=True)
    embed.add_field(name="擋下原因", value=failure_reason(event.detail) or "未知", inline=True)
    embed.add_field(name="事件 ID", value=str(event_id) if event_id is not None else "（寫入失敗）", inline=True)
    embed.add_field(name="對話內容（最後部分）", value=f"```\n{context.replace('```', 'ˋˋˋ')}\n```", inline=False)
    return embed
