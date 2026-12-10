"""成員記憶：從成員對 bot 說的話抽取關於本人的事，回覆時放進 system prompt。

記憶跨伺服器共用，但依來源伺服器區分用途：本人對話時其他伺服器的記憶只在本人問起時使用；
其他人問起時（`memories_in_guild`）與主動插話時只用同一個伺服器的記憶。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from pydantic_ai import Agent
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select

from starlib.ai_chat import quota
from starlib.ai_chat.model import memory_model, model_settings
from starlib.database import AIMemory, sqldb
from starlib.utils import nowtz

#: 每位成員最多保留的記憶條數，超過時刪最舊的
MAX_PER_MEMBER = 100
#: 每條記憶的字數上限（`ai_memory.content` 的長度）
MAX_CONTENT = 200
#: 抽取時附上的現有記憶條數；全部送出時最壞約 2 萬字，會超過 Gemma 每分鐘 16K token 的額度
PROMPT_MEMORIES = 30
OTHER_GUILDS_HEADER = "其他伺服器（只有本人問起時才使用，不要主動提起）"

_log = logging.getLogger(__name__)

EXTRACT_INSTRUCTIONS = f"""\
你負責整理 Discord 成員對 AI 角色「星羽」說的話，找出值得長期記住、發話者陳述關於自己的事實，例如喜好、經歷、身分、習慣、近況。

規則：
- 只記發話者明確說的、關於自己的事。關於其他人的事（即使發話者說得很肯定）、問句、假設、玩笑、角色扮演、星羽說的話，一律不記。
- 每條寫成一句以「我」開頭的完整陳述，不超過 {MAX_CONTENT} 字。
- 「已經記得的事」裡有的內容不要再輸出。
- 沒有值得記的新事實時，回傳空串列。"""

extract_agent = Agent(None, output_type=list[str], instructions=EXTRACT_INSTRUCTIONS, retries={"output": 0})


async def _off_loop[R](fn: Callable[..., R], *args) -> R:
    """在 thread 執行會查 DB 的同步函式，結束時釋放該 thread 的 session（同 `starDiscord.ai_chat.off_loop`）。"""

    def run() -> R:
        try:
            return fn(*args)
        finally:
            sqldb.release_session()

    return await asyncio.to_thread(run)


# ── 抽取 ──────────────────────────────────────────────────


async def extract(speaker_id: int, guild_id: int, text: str, replied_bot_text: str | None) -> bool:
    """從觸發訊息抽取發話者關於自己的事，寫入記憶；回傳這次是否寫入了新記憶。

    輸入只有觸發訊息、它回覆的 bot 訊息與該成員最近的記憶，不含頻道其他人的訊息。
    抽到的一律記在發話者名下；token 計入伺服器用量但不算一次 key 呼叫（Gemma 的額度另計）。
    """
    recent, model = await _off_loop(_prepare, speaker_id)
    result = await extract_agent.run(
        _extract_prompt(text, replied_bot_text, recent), model=model, model_settings=model_settings()
    )
    return await _off_loop(_save, speaker_id, guild_id, _clean(result.output), result.usage.total_tokens)


def _prepare(user_id: int):
    return _recent(user_id, PROMPT_MEMORIES), memory_model()


def _extract_prompt(text: str, replied_bot_text: str | None, recent: list[str]) -> str:
    known = "\n".join(f"- {m}" for m in recent) or "（沒有）"
    return "\n\n".join(
        [
            f"【發話者這次說的話】\n{text}",
            f"【這句話回覆的、星羽先前說的話】\n{replied_bot_text or '（沒有）'}",
            f"【已經記得的事】\n{known}",
        ]
    )


def _clean(facts: list[str]) -> list[str]:
    """去掉空白、重複與超過字數上限的條目；超長的整條捨棄，不截成半句。"""
    cleaned: list[str] = []
    for fact in facts:
        fact = fact.strip()
        if fact and len(fact) <= MAX_CONTENT and fact not in cleaned:
            cleaned.append(fact)
    return cleaned


def _save(user_id: int, guild_id: int, facts: list[str], tokens: int) -> bool:
    written = _store(user_id, guild_id, facts) if facts else False
    try:
        quota.record(guild_id, user_id, tokens, count_call=False)
    except Exception:
        # 用量只是統計；記錄失敗不該讓已寫入的記憶變成「沒寫入」
        _log.exception("memory extract usage record failed", extra={"guild_id": guild_id, "user_id": user_id})
    return written


def _store(user_id: int, guild_id: int, facts: list[str]) -> bool:
    """寫入與現有記憶不完全相同的條目，再把超過上限的最舊記憶刪掉；同一個交易。"""
    session = sqldb.session
    try:
        existing = set(
            session.exec(select(AIMemory.content).where(AIMemory.user_id == user_id, col(AIMemory.content).in_(facts)))
        )
        new = [f for f in facts if f not in existing]
        if not new:
            session.rollback()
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
        session.execute(delete(AIMemory).where(col(AIMemory.user_id) == user_id, col(AIMemory.id).not_in(keep)))
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return True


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


def context_for(speaker_id: int, guild_id: int, *, proactive: bool) -> str | None:
    """要放進 system prompt 的記憶；沒有可用的記憶時回 None。查 DB。

    `proactive=False`（本人對話）：本伺服器的在前，其他伺服器的另成一段並標示只在本人問起時使用。
    `proactive=True`（主動插話）：只有本伺服器的。
    """
    rows = sqldb.session.exec(
        select(AIMemory.content, AIMemory.source_guild_id)
        .where(AIMemory.user_id == speaker_id)
        .order_by(col(AIMemory.created_at), col(AIMemory.id))
    ).all()
    here = [content for content, source in rows if source == guild_id]
    elsewhere = [] if proactive else [content for content, source in rows if source != guild_id]
    if not here and not elsewhere:
        return None
    parts = [f"# 你記得的、關於成員（ID {speaker_id}）的事"]
    if here:
        parts.append("## 本伺服器\n" + "\n".join(f"- {m}" for m in here))
    if elsewhere:
        parts.append(f"## {OTHER_GUILDS_HEADER}\n" + "\n".join(f"- {m}" for m in elsewhere))
    return "\n\n".join(parts)


def memories_in_guild(user_id: int, guild_id: int) -> list[str]:
    """該成員在這個伺服器說過的記憶，依時間由舊到新；給其他人問起時用。查 DB。"""
    return list(
        sqldb.session.exec(
            select(AIMemory.content)
            .where(AIMemory.user_id == user_id, AIMemory.source_guild_id == guild_id)
            .order_by(col(AIMemory.created_at), col(AIMemory.id))
        )
    )
