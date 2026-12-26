"""成員資料：事實記憶與相處方式的唯一入口。不含提示詞措辭。

記憶只用在本人身上。跨伺服器共用，但依用途區分來源伺服器：回覆只拿同一個伺服器的，其他伺服器的只在本人問起時取回。
成員關閉記憶後（`set_disabled`）不寫入也不讀出使用，但既有記憶仍可用 `list_for`、`delete`、`delete_all` 查看與刪除。

相處方式（稱呼、語氣、梗）要照著做而不是只當資料，所以另存（`member_style`，只給本模組用），只在說好的伺服器生效。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from typing import NamedTuple

from sqlalchemy import delete as sql_delete
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from starlib.ai_chat import member_style, quota
from starlib.ai_chat.style import Change, Style
from starlib.database import AIMemory, AIMemoryPref, AIMessageLog, AIMessagePerson, AITopicMember, sqldb
from starlib.utils import nowtz

#: 每位成員最多保留的記憶條數，超過時刪最舊的
MAX_PER_MEMBER = 100
#: 每條記憶的字數上限（`ai_memory.content` 的長度）
MAX_CONTENT = 200
#: 抽取時附上的現有記憶條數；全部送出時最壞約 2 萬字，會超過 Gemma 每分鐘 16K token 的額度
PROMPT_MEMORIES = 30
_BIGINT_MAX = 2**63 - 1

_log = logging.getLogger(__name__)


class MemoryDisabled(Exception):
    """成員已關閉記憶，不能替他寫入。"""


def save(
    user_id: int,
    guild_id: int,
    facts: list[str],
    change: Change,
    said_at: datetime,
    tokens: int,
) -> bool:
    """寫入一次抽取的結果並記下用量；回傳這次是否新增或修改了內容。"""
    written = _store(user_id, guild_id, facts, change, said_at) if facts or change else False
    try:
        quota.record(guild_id, user_id, tokens, count_call=False)
    except Exception:
        # 用量只是統計；記錄失敗不該讓已寫入的記憶變成「沒寫入」
        _log.exception("memory extract usage record failed", extra={"guild_id": guild_id, "user_id": user_id})
    return written


def _store(
    user_id: int,
    guild_id: int,
    facts: list[str],
    change: Change | None = None,
    said_at: datetime | None = None,
) -> bool:
    """同一個交易寫入事實記憶與相處方式。"""
    session = sqldb.session
    try:
        _lock_member(session, user_id)
        # 抽取要跑數十秒，成員可能在這段期間關閉記憶
        if is_disabled(user_id):
            session.rollback()
            return False
        written = _add_facts(user_id, guild_id, facts) if facts else False
        if change:
            assert said_at is not None
            written |= member_style.apply(session, user_id, guild_id, change, said_at)
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise _without_parameters(exc) from None
    except BaseException:
        session.rollback()
        raise
    return written


def _without_parameters(exc: SQLAlchemyError) -> RuntimeError:
    """SQLAlchemy 的例外訊息附 SQL 參數，也就是成員的原文；換掉才能進 log。"""
    return RuntimeError(f"memory store failed: {type(exc).__name__}")


def _add_facts(user_id: int, guild_id: int, facts: list[str]) -> bool:
    """寫入與現有記憶不完全相同的條目，再把超過上限的最舊記憶刪掉。呼叫端掌管交易。"""
    session = sqldb.session
    existing = set(
        session.exec(select(AIMemory.content).where(AIMemory.user_id == user_id, col(AIMemory.content).in_(facts)))
    )
    new = [f for f in facts if f not in existing]
    if not new:
        return False
    now = nowtz()
    session.execute(
        pg_insert(AIMemory).values(
            [{"user_id": user_id, "content": f, "source_guild_id": guild_id, "created_at": now} for f in new]
        )
    )
    keep = (
        select(AIMemory.id)
        .where(AIMemory.user_id == user_id)
        .order_by(col(AIMemory.created_at).desc(), col(AIMemory.id).desc())
        .limit(MAX_PER_MEMBER)
    )
    session.execute(sql_delete(AIMemory).where(col(AIMemory.user_id) == user_id, col(AIMemory.id).not_in(keep)))
    return True


def _lock_member(session: Session, user_id: int) -> None:
    """同一位成員的寫入、關閉、刪除排隊到交易結束：抽取要跑數十秒，常有兩個同時在寫。"""
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"ai_memory:{user_id}", 0))))


def _recent(user_id: int, limit: int) -> list[str]:
    """最近的 `limit` 條，依時間由舊到新。"""
    rows = sqldb.session.exec(
        select(AIMemory.content)
        .where(AIMemory.user_id == user_id)
        .order_by(col(AIMemory.created_at).desc(), col(AIMemory.id).desc())
        .limit(limit)
    ).all()
    return list(reversed(rows))


# ── 讀取 ──────────────────────────────────────────────────


class Use(Enum):
    """拿成員資料做什麼；關閉記憶與伺服器範圍照它判斷。"""

    #: 回覆他本人：本伺服器的事實與相處方式
    REPLY = auto()
    #: 抽取：本伺服器的相處方式，加上不分伺服器最近的事實
    EXTRACT = auto()
    #: 本人問起：其他伺服器的事實
    RECALL = auto()


@dataclass(frozen=True)
class Profile:
    #: 依時間由舊到新
    facts: list[str]
    style: Style


def read(user_id: int, guild_id: int, use: Use) -> Profile | None:
    """給模型用的成員資料。查 DB。

    關閉記憶時回覆與本人問起拿到空的；抽取回 None，表示不要抽。
    """
    if is_disabled(user_id):
        return None if use is Use.EXTRACT else Profile([], Style())
    source = col(AIMemory.source_guild_id)
    if use is Use.EXTRACT:
        facts = _recent(user_id, PROMPT_MEMORIES)
    else:
        facts = list(
            sqldb.session.exec(
                select(AIMemory.content)
                .where(AIMemory.user_id == user_id, source != guild_id if use is Use.RECALL else source == guild_id)
                .order_by(col(AIMemory.created_at), col(AIMemory.id))
            )
        )
    style = Style() if use is Use.RECALL else member_style.read(sqldb.session, user_id, guild_id)
    return Profile(facts, style)


def names(guild_id: int) -> dict[int, str]:
    """成員在本伺服器約好的稱呼，給指向與遮蔽用；關閉記憶的成員也列出（別人的訊息可能提到）。查 DB。"""
    return member_style.addresses(sqldb.session, guild_id)


class Mention(NamedTuple):
    log_id: int
    part: str
    start: int
    length: int


@dataclass(frozen=True)
class PersonData:
    # 這個人的資料
    memories: list[AIMemory]
    styles: list[member_style.Item]
    #: 他說的對話
    said: list[AIMessageLog]
    # 提到他：別人的紀錄裡指到他的位置，只有 ID 與位置，沒有文字
    mentions: list[Mention]
    # 含他的話題：他發話或被提到
    topic_ids: list[int]


def all_about(user_id: int) -> PersonData:
    """資料庫裡跟這位成員有關的資料。查 DB。"""
    session = sqldb.session
    pointed = session.exec(
        select(AIMessagePerson)
        .join(AIMessageLog, col(AIMessageLog.id) == col(AIMessagePerson.log_id))
        .where(AIMessagePerson.user_id == user_id, AIMessageLog.trigger_author_id != user_id)
        .order_by(col(AIMessagePerson.log_id), col(AIMessagePerson.part), col(AIMessagePerson.start))
    )
    return PersonData(
        memories=list_for(user_id),
        styles=styles_of(user_id),
        said=list(
            session.exec(
                select(AIMessageLog).where(AIMessageLog.trigger_author_id == user_id).order_by(col(AIMessageLog.id))
            )
        ),
        mentions=[Mention(p.log_id, p.part, p.start, p.length) for p in pointed],
        topic_ids=list(
            session.exec(
                select(AITopicMember.topic_id)
                .where(AITopicMember.user_id == user_id)
                .order_by(col(AITopicMember.topic_id))
            )
        ),
    )


# ── 成員自己管理與營運查看 ─────────────────────────────────
# ID 超出 signed bigint 的資料不可能存在，一律當作查無，不讓 DB 報錯


def list_for(user_id: int) -> list[AIMemory]:
    """該成員的所有記憶，新到舊；不受關閉記憶影響。查 DB。"""
    if user_id > _BIGINT_MAX:
        return []
    return list(
        sqldb.session.exec(
            select(AIMemory)
            .where(AIMemory.user_id == user_id)
            .order_by(col(AIMemory.created_at).desc(), col(AIMemory.id).desc())
        )
    )


def delete(user_id: int, memory_id: int) -> bool:
    """刪除該成員的一條記憶；不存在或屬於別人時回 False。寫 DB。"""
    if memory_id > _BIGINT_MAX:
        return False
    return _delete_where(user_id, col(AIMemory.id) == memory_id) > 0


def styles_of(user_id: int) -> list[member_style.Item]:
    """該成員在所有伺服器的相處方式；不受關閉記憶影響。查 DB。"""
    if user_id > _BIGINT_MAX:
        return []
    return member_style.items(sqldb.session, user_id)


def delete_style(user_id: int, ref: str) -> bool:
    """刪除該成員的一項相處方式；`ref` 查無或屬於別人時回 False。寫 DB。"""
    if user_id > _BIGINT_MAX:
        return False
    return _write_style(user_id, lambda session: member_style.forget(session, user_id, ref, nowtz()))


def add_style(user_id: int, guild_id: int, kind: member_style.ItemKind, text: str) -> member_style.Item:
    """bot 擁有者幫成員新增一項（稱呼與語氣是覆寫）。寫 DB。

    Raises:
        MemoryDisabled: 成員已關閉記憶。
        member_style.Rejected: 值不合規。
    """

    def write(session):
        if is_disabled(user_id):
            raise MemoryDisabled
        return member_style.add(session, user_id, guild_id, kind, text, nowtz())

    return _write_style(user_id, write)


def edit_style(user_id: int, ref: str, text: str) -> member_style.Item | None:
    """bot 擁有者修改一項；`ref` 查無或屬於別人時回 None。丟出的例外同 `add_style`。寫 DB。"""
    if user_id > _BIGINT_MAX:
        return None

    def write(session):
        if is_disabled(user_id):
            raise MemoryDisabled
        return member_style.edit(session, user_id, ref, text, nowtz())

    return _write_style(user_id, write)


def _write_style[R](user_id: int, write: Callable[[Session], R]) -> R:
    """在成員鎖與同一個交易裡執行 `write`。"""
    session = sqldb.session
    try:
        _lock_member(session, user_id)
        result = write(session)
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise _without_parameters(exc) from None
    except BaseException:
        session.rollback()
        raise
    return result


def delete_all(user_id: int) -> int:
    """刪除該成員的所有記憶與相處方式，回傳刪掉的條數。寫 DB。"""
    return _delete_where(user_id, styles=True)


def _delete_where(user_id: int, *conditions, styles: bool = False) -> int:
    if user_id > _BIGINT_MAX:
        return 0
    session = sqldb.session
    try:
        _lock_member(session, user_id)
        result = session.execute(sql_delete(AIMemory).where(col(AIMemory.user_id) == user_id, *conditions))
        cleared = member_style.forget_all(session, user_id, nowtz()) if styles else 0
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return result.rowcount + cleared  # pyright: ignore[reportAttributeAccessIssue]


def is_disabled(user_id: int) -> bool:
    """該成員是否關閉了記憶。查 DB。"""
    if user_id > _BIGINT_MAX:
        return False
    row = sqldb.session.exec(select(AIMemoryPref.disabled).where(AIMemoryPref.user_id == user_id)).first()
    return bool(row)


def set_disabled(user_id: int, disabled: bool) -> None:
    """關閉或恢復該成員的記憶；既有記憶不動。寫 DB。"""
    values = {"disabled": disabled, "updated_at": nowtz()}
    session = sqldb.session
    try:
        _lock_member(session, user_id)
        session.execute(
            pg_insert(AIMemoryPref)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(index_elements=[col(AIMemoryPref.user_id)], set_=values)
        )
        session.commit()
    except BaseException:
        session.rollback()
        raise
