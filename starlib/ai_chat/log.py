"""對話紀錄：寫入、查詢與 30 天到期清除。同步函式，由呼叫端放在 thread 上執行。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from starlib.ai_chat import memory
from starlib.ai_chat.model import FailureKind
from starlib.ai_chat.style import find_names
from starlib.ai_chat.tool_trace import ToolCall
from starlib.database import AIMessageLog, AIMessagePerson, sqldb
from starlib.utils import nowtz

#: 紀錄保留的天數，查詢與清除都以此為界
RETENTION_DAYS = 30
#: ops console 每頁的筆數
PAGE_SIZE = 50
_USER_MENTION = re.compile(r"<@!?(\d+)>")
_BIGINT_MAX = 2**63 - 1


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
    #: 開始處理時本伺服器每位成員的稱呼；原文提到的記下位置
    guild_addresses: Mapping[int, str] = field(default_factory=dict)
    #: 星羽自己；提到她不記位置
    bot_id: int | None = None


def _cutoff() -> datetime:
    return nowtz() - timedelta(days=RETENTION_DAYS)


def record_exchange(ex: Exchange) -> None:
    """寫一筆紀錄；`at` 是觸發訊息的時間。"""
    session = sqldb.session
    try:
        disabled = memory.is_disabled(ex.trigger_author_id)
        row = AIMessageLog(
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
            analysis_excluded=disabled,
        )
        session.add(row)
        session.flush()
        # 同一個稱呼多人用時指向發話者
        names = dict.fromkeys(ex.own_addresses, ex.trigger_author_id)
        for user_id, address in ex.guild_addresses.items():
            names.setdefault(address, user_id)
        _point(session, row, names, skip=ex.bot_id)
        session.commit()
    except BaseException:
        session.rollback()
        raise


def _point(session: Session, row: AIMessageLog, names: Mapping[str, int], *, skip: int | None = None) -> None:
    """記下 `row` 的原文在哪裡指到哪位成員：mention 看 ID，`names` 的名稱看文字。只存 ID 與位置。"""
    values = []
    for part, content in (("trigger", row.trigger_content), ("reply", row.reply_content)):
        if content is None:
            continue
        spans = [(m.start(), len(m[0]), int(m[1])) for m in _USER_MENTION.finditer(content)]
        spans += find_names(content, names)
        values += [
            {"log_id": row.id, "part": part, "start": start, "length": length, "user_id": user_id}
            for start, length, user_id in spans
            # 手打的假 mention 可能超出 bigint，寫不進去會讓整筆紀錄消失
            if user_id <= _BIGINT_MAX and user_id != skip
        ]
    if values:
        session.execute(pg_insert(AIMessagePerson).values(values).on_conflict_do_nothing())


def point_to_author(trigger_message_id: int, addresses: list[str]) -> None:
    """抽取比回覆慢：本則訊息抽出的稱呼，事後在原文裡補記位置。沒有該則紀錄時不做事。"""
    session = sqldb.session
    try:
        row = session.exec(select(AIMessageLog).where(AIMessageLog.trigger_message_id == trigger_message_id)).first()
        if row is not None:
            _point(session, row, dict.fromkeys(addresses, row.trigger_author_id))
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
