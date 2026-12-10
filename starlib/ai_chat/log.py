"""對話紀錄：寫入與 30 天到期清除。同步函式，由呼叫端放在 thread 上執行。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete
from sqlmodel import col

from starlib.database import AIMessageLog, sqldb
from starlib.utils import nowtz

#: 紀錄保留的天數，查詢與清除都以此為界
RETENTION_DAYS = 30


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


def _cutoff() -> datetime:
    return nowtz() - timedelta(days=RETENTION_DAYS)


def record_exchange(ex: Exchange) -> None:
    """寫一筆紀錄；`at` 是觸發訊息的時間。"""
    try:
        sqldb.session.add(
            AIMessageLog(
                at=ex.trigger_at,
                guild_id=ex.guild_id,
                channel_id=ex.channel_id,
                kind=ex.kind,
                trigger_message_id=ex.trigger_message_id,
                trigger_author_id=ex.trigger_author_id,
                trigger_content=ex.trigger_content,
                reply_message_id=ex.reply_message_id,
                reply_content=ex.reply_content,
                outcome=ex.outcome,
            )
        )
        sqldb.commit()
    except BaseException:
        sqldb.session.rollback()
        raise


def purge_expired() -> int:
    """刪除超過保留期限的紀錄，回傳刪除筆數。"""
    try:
        result = sqldb.session.execute(delete(AIMessageLog).where(col(AIMessageLog.at) < _cutoff()))
        sqldb.commit()
        return result.rowcount
    except BaseException:
        sqldb.session.rollback()
        raise
    finally:
        sqldb.release_session()
