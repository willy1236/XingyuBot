"""對話紀錄：寫入、查詢與 30 天到期清除。同步函式，由呼叫端放在 thread 上執行。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete, update
from sqlmodel import Session, col, select

from starlib.ai_chat import member_style, memory
from starlib.ai_chat.model import FailureKind
from starlib.ai_chat.tool_trace import ToolCall
from starlib.database import AIMessageLog, sqldb
from starlib.utils import nowtz

#: 紀錄保留的天數，查詢與清除都以此為界
RETENTION_DAYS = 30
#: ops console 每頁的筆數
PAGE_SIZE = 50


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
    failure_kind: FailureKind | None = None
    #: 主模型的請求次數，含 503
    sent_requests: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None
    config_version: str | None = None
    #: `tool_trace.entry` 的清單；沒有呼叫 tool 為 None
    tool_calls: list[ToolCall] | None = None
    #: 這則對話用到與講到的發話者稱呼
    own_addresses: frozenset[str] = frozenset()
    #: 開始處理時本伺服器每位成員的稱呼；只有原文提到的會存進紀錄
    guild_addresses: Mapping[int, str] = field(default_factory=dict)


def _cutoff() -> datetime:
    return nowtz() - timedelta(days=RETENTION_DAYS)


def record_exchange(ex: Exchange) -> None:
    """寫一筆紀錄；`at` 是觸發訊息的時間。"""
    session = sqldb.session
    try:
        disabled = memory.is_disabled(ex.trigger_author_id)
        session.add(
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
                failure_kind=ex.failure_kind,
                sent_requests=ex.sent_requests,
                input_tokens=ex.input_tokens,
                output_tokens=ex.output_tokens,
                duration_ms=ex.duration_ms,
                config_version=ex.config_version,
                tool_calls=ex.tool_calls,
                # 關閉記憶的成員不另存稱呼
                member_addresses=None
                if disabled
                else _attached_addresses(
                    None,
                    ex.trigger_author_id,
                    ex.own_addresses,
                    ex.guild_addresses,
                    (ex.trigger_content, ex.reply_content),
                ),
                analysis_excluded=disabled,
            )
        )
        session.commit()
    except BaseException:
        session.rollback()
        raise


def _attached_addresses(
    stored: dict[str, list[str]] | None,
    author_id: int,
    own: Iterable[str],
    guild_addresses: Mapping[int, str],
    texts: tuple[str | None, ...],
) -> dict[str, list[str]] | None:
    """紀錄要附的稱呼，依擁有者分：發話者自己的，加上原文提到的其他成員的。查 DB。"""
    found = {user: set(names) for user, names in (stored or {}).items()}
    if own := set(own):
        found.setdefault(str(author_id), set()).update(own)
    for user_id, address in guild_addresses.items():
        mentioned = any(member_style.mentions(text, address) for text in texts if text)
        if mentioned and not memory.is_disabled(user_id):
            found.setdefault(str(user_id), set()).add(address)
    return {user: sorted(names) for user, names in found.items()} or None


def add_member_addresses(trigger_message_id: int, addresses: list[str]) -> None:
    """把發話者的稱呼併進該則紀錄：抽取比回覆慢，抽到的稱呼要事後補上。沒有該則紀錄時不做事。"""
    session = sqldb.session
    try:
        row = session.exec(
            select(AIMessageLog)
            .where(AIMessageLog.trigger_message_id == trigger_message_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
        if row is not None and not (row.analysis_excluded or memory.is_disabled(row.trigger_author_id)):
            row.member_addresses = _attached_addresses(row.member_addresses, row.trigger_author_id, addresses, {}, ())
        session.commit()
    except BaseException:
        session.rollback()
        raise


def list_page(
    session: Session, guild_id: int | None = None, user_id: int | None = None, offset: int = 0
) -> list[AIMessageLog]:
    """30 天內的紀錄，新的在前；`user_id` 篩觸發者。多讀一筆以判斷有沒有下一頁。"""
    stmt = select(AIMessageLog).where(col(AIMessageLog.at) >= _cutoff())
    if guild_id is not None:
        stmt = stmt.where(AIMessageLog.guild_id == guild_id)
    if user_id is not None:
        stmt = stmt.where(AIMessageLog.trigger_author_id == user_id)
    stmt = (
        stmt.order_by(col(AIMessageLog.at).desc(), col(AIMessageLog.id).desc())
        .offset(max(offset, 0))
        .limit(PAGE_SIZE + 1)
        .execution_options(populate_existing=True)
    )
    return list(session.exec(stmt).all())


def get(log_id: int) -> AIMessageLog | None:
    """單筆紀錄；不存在或已超過保留期限回 None。"""
    row = sqldb.session.get(AIMessageLog, log_id, populate_existing=True)
    if row is None or row.at < _cutoff():
        return None
    return row


def mark_reply_deleted(log_id: int) -> None:
    """標示 bot 回覆已刪除；已標示過的保留第一次的時間。"""
    try:
        sqldb.session.execute(
            update(AIMessageLog)
            .where(col(AIMessageLog.id) == log_id, col(AIMessageLog.reply_deleted_at).is_(None))
            .values(reply_deleted_at=nowtz())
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
