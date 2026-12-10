"""對話紀錄（A-04 實作）；A-02 只定義型別與 no-op。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class Exchange:
    guild_id: int
    #: 實際的頻道 ID，thread 裡記 thread ID
    channel_id: int
    kind: Literal["reply", "proactive"]
    trigger_message_id: int
    trigger_author_id: int
    trigger_content: str
    trigger_at: datetime
    reply_message_id: int | None
    reply_content: str | None
    outcome: Literal["replied", "limited", "error", "safety_blocked"]


def record_exchange(ex: Exchange) -> None:
    """寫 DB。"""
