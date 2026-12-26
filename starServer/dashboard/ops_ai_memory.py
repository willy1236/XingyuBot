"""bot owner 營運入口的 AI 成員記憶頁：查看、刪除任一成員的記憶。

GET    /dashboard/ops/ai/memories?user_id=                     {"disabled", "memories": [...], "styles": [...]}
                                                               memories 新到舊（每人最多 100 條，不分頁）
DELETE /dashboard/ops/ai/memories/{user_id}/{memory_id}        204；不存在或不屬於該成員 404 memory_not_found
DELETE /dashboard/ops/ai/memories/{user_id}/style/{ref}        204；ref 查無、不屬於該成員或格式不符 404 memory_not_found
DELETE /dashboard/ops/ai/memories/{user_id}                    204，相處方式一起刪；本來就沒有也是 204

錯誤：403 not_bot_owner；400 invalid_id（ID 格式）、invalid_request（缺 user_id）。
styles 是相處方式：{"ref", "guild_id", "guild_name", "kind", "text"}，kind 是 address、tone、joke。
來源伺服器名稱經 bot 快取讀取；查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends

from starlib import sclient
from starlib.ai_chat import memory
from starlib.ai_chat.member_style import Item
from starlib.database import AIMemory

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(require_bot_owner)])


async def _guild_names(guild_ids: set[int]) -> dict[int, str]:
    """在 bot loop 讀快取。"""
    bot = sclient.bot
    if bot is None or not guild_ids or not bot.is_ready():
        return {}

    async def collect() -> dict[int, str]:
        guilds = {i: bot.get_guild(i) for i in guild_ids}
        return {i: g.name for i, g in guilds.items() if g is not None}

    return await asyncio.wrap_future(bot.submit(collect()))


def _memory_json(row: AIMemory, names: dict[int, str]) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "content": row.content,
        "source_guild_id": str(row.source_guild_id),
        "source_guild_name": names.get(row.source_guild_id),
        "created_at": row.created_at.isoformat(),
    }


def _style_json(item: Item, names: dict[int, str]) -> dict[str, Any]:
    return {
        "ref": item.ref,
        "guild_id": str(item.guild_id),
        "guild_name": names.get(item.guild_id),
        "kind": item.kind,
        "text": item.text,
    }


@router.get("/memories")
async def list_memories(user_id: str):
    uid = _parse_id(user_id)
    disabled, rows, styles = await run_db(
        lambda: (memory.is_disabled(uid), memory.list_for(uid), memory.styles_of(uid))
    )
    names = await _guild_names({r.source_guild_id for r in rows} | {s.guild_id for s in styles})
    return {
        "disabled": disabled,
        "memories": [_memory_json(r, names) for r in rows],
        "styles": [_style_json(s, names) for s in styles],
    }


@router.delete("/memories/{user_id}/{memory_id}", status_code=204)
async def delete_memory(user_id: str, memory_id: str):
    uid, mid = _parse_id(user_id), _parse_id(memory_id)
    if not await run_db(lambda: memory.delete(uid, mid)):
        raise DashboardError(404, "memory_not_found")


@router.delete("/memories/{user_id}/style/{ref}", status_code=204)
async def delete_style(user_id: str, ref: str):
    uid = _parse_id(user_id)
    if not await run_db(lambda: memory.delete_style(uid, ref)):
        raise DashboardError(404, "memory_not_found")


@router.delete("/memories/{user_id}", status_code=204)
async def delete_all_memories(user_id: str):
    uid = _parse_id(user_id)
    await run_db(lambda: memory.delete_all(uid))
