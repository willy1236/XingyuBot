"""被 safety 擋下的對話（可疑事件）：寫入、查詢與 30 天到期清除。同步函式，由呼叫端放在 thread 上執行。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete
from sqlmodel import Session, col, select

from starlib.database import AISafetyEvent, sqldb
from starlib.utils import nowtz

#: ops console 每頁的筆數
PAGE_SIZE = 50
#: 事件保留的天數，查詢與清除都以此為界
RETENTION_DAYS = 30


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
    #: 模型例外的 `str(exc)`
    detail: str


def _cutoff() -> datetime:
    return nowtz() - timedelta(days=RETENTION_DAYS)


def record(event: BlockedEvent) -> int:
    """寫一筆事件，`at` 是寫入時間；回傳事件 ID。"""
    try:
        row = AISafetyEvent(
            at=nowtz(),
            guild_id=event.guild_id,
            channel_id=event.channel_id,
            user_id=event.user_id,
            kind=event.kind,
            trigger_message_id=event.trigger_message_id,
            context=event.context,
            detail=event.detail,
        )
        sqldb.session.add(row)
        sqldb.commit()
        assert row.id is not None
        return row.id
    except BaseException:
        sqldb.session.rollback()
        raise


def list_page(session: Session, offset: int = 0) -> list[AISafetyEvent]:
    """30 天內的事件，新的在前，多讀一筆以判斷有沒有下一頁。"""
    stmt = (
        select(AISafetyEvent)
        .where(col(AISafetyEvent.at) >= _cutoff())
        .order_by(col(AISafetyEvent.at).desc(), col(AISafetyEvent.id).desc())
        .offset(max(offset, 0))
        .limit(PAGE_SIZE + 1)
    )
    return list(session.exec(stmt).all())


def get(event_id: int) -> AISafetyEvent | None:
    """不存在或已超過保留期限都回 None。"""
    row = sqldb.session.get(AISafetyEvent, event_id, populate_existing=True)
    if row is None or row.at < _cutoff():
        return None
    return row


def purge_expired() -> int:
    """刪除超過保留期限的事件，回傳刪除筆數。"""
    try:
        result = sqldb.session.execute(delete(AISafetyEvent).where(col(AISafetyEvent.at) < _cutoff()))
        sqldb.commit()
        return result.rowcount
    except BaseException:
        sqldb.session.rollback()
        raise
    finally:
        sqldb.release_session()
