"""bot owner 營運入口的 AI 話題分析頁。

GET /dashboard/ops/ai/topics?offset=   保留期內的話題，新的在前，每頁 `topics.PAGE_SIZE` 筆

錯誤：403 not_bot_owner。名稱經 bot 快取讀取；查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from starlib import sclient, sqldb
from starlib.ai_chat import config_version, topics
from starlib.database import AITopic

from .db import run_db
from .ops import require_bot_owner

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(require_bot_owner)])

type _Names = tuple[dict[int, str | None], dict[int, str | None]]


async def _names(rows: list[AITopic]) -> _Names:
    """(伺服器, 頻道) 名稱；在 bot loop 讀快取。"""
    bot = sclient.bot
    if bot is None or not rows or not bot.is_ready():
        return {}, {}

    async def collect() -> _Names:
        guilds = {r.guild_id: bot.get_guild(r.guild_id) for r in rows}
        channels = {r.channel_id: bot.get_channel(r.channel_id) for r in rows}
        return (
            {i: g.name if g is not None else None for i, g in guilds.items()},
            {i: getattr(c, "name", None) for i, c in channels.items()},
        )

    return await asyncio.wrap_future(bot.submit(collect()))


def _entry_json(row: AITopic, names: _Names, bases: dict[str, str]) -> dict[str, Any]:
    guilds, channels = names
    return {
        "id": str(row.id),
        "guild_id": str(row.guild_id),
        "guild_name": guilds.get(row.guild_id),
        "channel_id": str(row.channel_id),
        "channel_name": channels.get(row.channel_id),
        "started_at": row.started_at.isoformat(),
        "ended_at": row.ended_at.isoformat(),
        "row_count": row.row_count,
        "exchange_count": row.exchange_count,
        "status": row.status,
        "resolved": row.resolved,
        "corrected": row.corrected,
        "dissatisfied": row.dissatisfied,
        "category": row.category,
        "summary": row.summary,
        "config_version": row.config_version,
        "base_version": bases.get(row.config_version) if row.config_version is not None else None,
        "mixed_version": row.mixed_version,
        "analyzer_version": row.analyzer_version,
        "analyzed_at": None if row.analyzed_at is None else row.analyzed_at.isoformat(),
    }


async def _entries_json(rows: list[AITopic]) -> list[dict[str, Any]]:
    versions = {r.config_version for r in rows if r.config_version is not None}
    bases = await run_db(lambda: config_version.base_versions(sqldb.session, versions))
    names = await _names(rows)
    return [_entry_json(r, names, bases) for r in rows]


@router.get("/topics")
async def list_topics(offset: Annotated[int, Query(ge=0)] = 0):
    rows = await run_db(lambda: topics.list_page(sqldb.session, offset))
    return {
        "entries": await _entries_json(rows[: topics.PAGE_SIZE]),
        "has_next": len(rows) > topics.PAGE_SIZE,
    }
