"""bot owner 營運入口的 AI 可疑事件頁：被 Gemini safety 擋下的對話。

GET /dashboard/ops/ai/events?offset=     30 天內的事件（新的在前，每頁 50 筆），不含對話內容
GET /dashboard/ops/ai/events/{id}        單筆事件，加上送給模型的對話內容（context）與模型例外全文（detail）

錯誤：403 not_bot_owner；400 invalid_id（id 格式）；404 event_not_found（不存在、超過 30 天）。
名稱經 bot 快取讀取；bot 不在該伺服器、查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from sentry_bootstrap import ai_request
from starlib import sclient, sqldb
from starlib.ai_chat import safety_events
from starlib.ai_chat.model import failure_reason
from starlib.database import AISafetyEvent

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(ai_request), Depends(require_bot_owner)])

BIGINT_MAX = 2**63 - 1

type _Names = dict[str, dict[int, str | None]]


async def _names(rows: list[AISafetyEvent]) -> _Names:
    """伺服器、頻道、成員的名稱；在 bot loop 讀快取。"""
    guild_ids = {r.guild_id for r in rows}
    channel_ids = {r.channel_id for r in rows}
    user_ids = {r.user_id for r in rows if r.user_id is not None}
    bot = sclient.bot
    if bot is None or not rows or not bot.is_ready():
        return {"guild": {}, "channel": {}, "user": {}}

    async def collect() -> _Names:
        guilds = {i: bot.get_guild(i) for i in guild_ids}
        channels = {i: bot.get_channel(i) for i in channel_ids}
        users = {i: bot.get_user(i) for i in user_ids}
        return {
            "guild": {i: g.name for i, g in guilds.items() if g is not None},
            "channel": {i: getattr(c, "name", None) for i, c in channels.items() if c is not None},
            "user": {i: u.global_name or u.name for i, u in users.items() if u is not None},
        }

    return await asyncio.wrap_future(bot.submit(collect()))


def _entry_json(row: AISafetyEvent, names: _Names) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "at": row.at.isoformat(),
        "kind": row.kind,
        "guild_id": str(row.guild_id),
        "guild_name": names["guild"].get(row.guild_id),
        "channel_id": str(row.channel_id),
        "channel_name": names["channel"].get(row.channel_id),
        "user_id": None if row.user_id is None else str(row.user_id),
        "user_name": None if row.user_id is None else names["user"].get(row.user_id),
        "trigger_message_id": str(row.trigger_message_id),
        "message_url": f"https://discord.com/channels/{row.guild_id}/{row.channel_id}/{row.trigger_message_id}",
        "reason": failure_reason(row.detail),
    }


@router.get("/events")
async def list_events(offset: Annotated[int, Query(ge=0)] = 0):
    rows = await run_db(lambda: safety_events.list_page(sqldb.session, offset))
    page = rows[: safety_events.PAGE_SIZE]
    names = await _names(page)
    return {"entries": [_entry_json(r, names) for r in page], "has_next": len(rows) > safety_events.PAGE_SIZE}


@router.get("/events/{event_id}")
async def get_event(event_id: str):
    eid = _parse_id(event_id)
    # _parse_id 放行到 2^64-1，但 id 是 signed bigint；超出範圍的事件不可能存在
    row = await run_db(lambda: safety_events.get(eid)) if eid <= BIGINT_MAX else None
    if row is None:
        raise DashboardError(404, "event_not_found")
    names = await _names([row])
    return {**_entry_json(row, names), "context": row.context, "detail": row.detail}
