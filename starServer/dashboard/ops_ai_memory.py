"""bot owner 營運入口的 AI 成員記憶頁：查看、刪除任一成員的記憶。

GET    /dashboard/ops/ai/memories?user_id=                     {"disabled", "memories": [...], "styles": [...]}
                                                               memories 新到舊（每人最多 100 條，不分頁）
DELETE /dashboard/ops/ai/memories/{user_id}/{memory_id}        204；不存在或不屬於該成員 404 memory_not_found
DELETE /dashboard/ops/ai/memories/{user_id}/style/{ref}        204；ref 查無、不屬於該成員或格式不符 404 memory_not_found
DELETE /dashboard/ops/ai/memories/{user_id}                    204，相處方式一起刪；本來就沒有也是 204
POST   /dashboard/ops/ai/memories/{user_id}/style              {"guild_id", "kind", "text"}；稱呼與語氣是覆寫，梗是新增
PUT    /dashboard/ops/ai/memories/{user_id}/style/{ref}        {"text"}；梗改過內容後 ref 跟著變

錯誤：403 not_bot_owner；400 invalid_id（ID 格式）、invalid_request（缺 user_id、缺欄位或未知的 kind）；
400 invalid_field 附 field、reason；409 memory_disabled。
styles 是相處方式：{"ref", "guild_id", "guild_name", "kind", "text", "source"}，kind 是 address、tone、joke，
source 是 member 或 owner；POST 與 PUT 成功回 200 與寫入的那一項。
來源伺服器名稱經 bot 快取讀取；查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from sentry_bootstrap import ai_request
from starlib import sclient
from starlib.ai_chat import memory
from starlib.ai_chat.member_style import Item, ItemKind, Rejected
from starlib.database import AIMemory

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(ai_request), Depends(require_bot_owner)])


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
        "source": item.source,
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


class _AddStyle(BaseModel):
    guild_id: str
    kind: ItemKind
    text: str


class _EditStyle(BaseModel):
    text: str


async def _write_style(write: Callable[[], Item | None]) -> dict[str, Any]:
    try:
        item = await run_db(write)
    except Rejected as exc:
        raise DashboardError(400, "invalid_field", field="text", reason=str(exc)) from None
    except memory.MemoryDisabled:
        raise DashboardError(409, "memory_disabled") from None
    if item is None:
        raise DashboardError(404, "memory_not_found")
    return _style_json(item, await _guild_names({item.guild_id}))


def _bigint_id(raw: str) -> int:
    """要寫進 DB 的 ID：超出 signed bigint 的存不進去。"""
    value = _parse_id(raw)
    if value >= 2**63:
        raise DashboardError(400, "invalid_id")
    return value


@router.post("/memories/{user_id}/style")
async def add_style(user_id: str, body: _AddStyle):
    uid, guild_id = _bigint_id(user_id), _bigint_id(body.guild_id)
    return await _write_style(lambda: memory.add_style(uid, guild_id, body.kind, body.text))


@router.put("/memories/{user_id}/style/{ref}")
async def edit_style(user_id: str, ref: str, body: _EditStyle):
    uid = _parse_id(user_id)
    return await _write_style(lambda: memory.edit_style(uid, ref, body.text))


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
