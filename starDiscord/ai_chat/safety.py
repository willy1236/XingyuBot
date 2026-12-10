"""被 safety 擋下的對話（A-10 實作回報與紀錄）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from starDiscord.bot import DiscordBot


@dataclass(frozen=True)
class BlockedEvent:
    guild_id: int
    #: 實際的頻道 ID，thread 裡記 thread ID
    channel_id: int
    user_id: int | None
    kind: Literal["reply", "proactive"]
    trigger_message_id: int
    #: 送給模型的完整對話文字
    context: str
    detail: str


async def report_blocked(bot: DiscordBot, event: BlockedEvent) -> None:
    """A-10 實作。"""
