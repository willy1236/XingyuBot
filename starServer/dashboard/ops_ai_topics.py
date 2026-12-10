"""bot owner 營運入口的 AI 話題分析頁。

GET /dashboard/ops/ai/topics?offset=&guild_id=&category=&version=   保留期內的話題，新的在前，每頁 `topics.PAGE_SIZE` 筆
GET /dashboard/ops/ai/topics/stats?guild_id=&version=&exclude_mixed=  統計；比較版本時帶 exclude_mixed=true
GET /dashboard/ops/ai/topics/{id}      單一話題加上原始對話（`/logs` 的格式，只含 30 天內）與已過期的則數
GET /dashboard/ops/ai/versions         設定版本清單，全域版本底下列各完整版本
GET /dashboard/ops/ai/versions/{version}   版本內容；全域版本不含各伺服器的部分

`version` 篩選是全域版本時包含它底下的所有完整版本。
錯誤：403 not_bot_owner；400 invalid_id（ID 格式）；404 topic_not_found、version_not_found。名稱經 bot 快取讀取；查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from itertools import groupby
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from starlib import sclient, sqldb
from starlib.ai_chat import config_version, topics
from starlib.database import AITopic

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_ai_logs import entries_json
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(require_bot_owner)])

BIGINT_MAX = 2**63 - 1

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


def _guild_id(raw: str | None) -> int | None:
    # _parse_id 放行到 2^64-1，但欄位是 signed bigint；超出範圍的伺服器不會有話題，改查不存在的 -1
    if raw is None:
        return None
    value = _parse_id(raw)
    return value if value <= BIGINT_MAX else -1


@router.get("/topics")
async def list_topics(
    offset: Annotated[int, Query(ge=0)] = 0,
    guild_id: str | None = None,
    category: str | None = None,
    version: str | None = None,
):
    gid = _guild_id(guild_id)
    rows = await run_db(lambda: topics.list_page(sqldb.session, offset, gid, category, version))
    return {
        "entries": await _entries_json(rows[: topics.PAGE_SIZE]),
        "has_next": len(rows) > topics.PAGE_SIZE,
    }


# 要宣告在 /topics/{topic_id} 之前，否則 stats 會被當成 ID
@router.get("/topics/stats")
async def topic_stats(guild_id: str | None = None, version: str | None = None, exclude_mixed: bool = False):
    gid = _guild_id(guild_id)
    return asdict(await run_db(lambda: topics.stats(gid, version, exclude_mixed=exclude_mixed)))


@router.get("/topics/{topic_id}")
async def get_topic(topic_id: str):
    tid = _parse_id(topic_id)
    found = await run_db(lambda: topics.get(tid)) if tid <= BIGINT_MAX else None
    if found is None:
        raise DashboardError(404, "topic_not_found")
    topic, rows = found
    return {
        **(await _entries_json([topic]))[0],
        "entries": await entries_json(rows),
        "expired_count": topic.row_count - len(rows),
    }


@router.get("/versions")
async def list_versions():
    def load():
        return config_version.list_all(sqldb.session), topics.topic_counts()

    versions, counts = await run_db(load)
    groups = []
    for base_version, rows in groupby(sorted(versions, key=lambda v: v.base_version), key=lambda v: v.base_version):
        full = sorted(rows, key=lambda v: v.first_seen_at, reverse=True)
        groups.append(
            {
                "base_version": base_version,
                "first_seen_at": full[-1].first_seen_at.isoformat(),
                "topic_count": sum(counts.get(v.version, 0) for v in full),
                "versions": [
                    {
                        "version": v.version,
                        "first_seen_at": v.first_seen_at.isoformat(),
                        "topic_count": counts.get(v.version, 0),
                    }
                    for v in full
                ],
            }
        )
    return sorted(groups, key=lambda g: g["first_seen_at"], reverse=True)


@router.get("/versions/{version}")
async def get_version(version: str):
    content = await run_db(lambda: config_version.get_content(sqldb.session, version))
    if content is None:
        raise DashboardError(404, "version_not_found")
    return {**asdict(content), "first_seen_at": content.first_seen_at.isoformat()}
