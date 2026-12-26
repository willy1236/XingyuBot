"""bot owner 營運入口的 AI 對話紀錄頁：瀏覽 30 天內的紀錄、刪除 bot 的回覆。

GET    /dashboard/ops/ai/logs?guild_id=&user_id=&offset=   新的在前，每頁 `log.PAGE_SIZE` 筆；user_id 篩觸發者
DELETE /dashboard/ops/ai/logs/{id}/reply                   刪除 Discord 上的 bot 回覆並標示已刪除，回該筆紀錄；
                                                           訊息或頻道已不存在算成功；已標示刪除時不呼叫 Discord

錯誤：403 not_bot_owner；400 invalid_id（ID 格式）；404 log_not_found（不存在或超過 30 天）；409 no_reply（沒有 bot 回覆）；
403 bot_forbidden（bot 沒有權限刪除，含已離開該伺服器）；502 delete_failed（其他 Discord 錯誤）；503 bot_unavailable（刪除時 bot 未 ready）。
不用 bot_not_in_guild：前端收到會整頁導回伺服器列表。列表的名稱經 bot 快取讀取，查不到或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import discord
from fastapi import APIRouter, Depends, Query

from sentry_bootstrap import ai_request
from starlib import sclient, sqldb
from starlib.ai_chat import config_version, log
from starlib.database import AIMessageLog

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(ai_request), Depends(require_bot_owner)])

BIGINT_MAX = 2**63 - 1

type Names = tuple[dict[int, str | None], dict[int, str | None], dict[int, str | None]]


def _optional_id(raw: str | None) -> int | None:
    return None if raw is None else _parse_id(raw)


async def _names(rows: list[AIMessageLog]) -> Names:
    """(伺服器, 頻道, 使用者) 名稱；在 bot loop 一次讀完快取。"""
    bot = sclient.bot
    if bot is None or not rows or not bot.is_ready():
        return {}, {}, {}

    async def collect() -> Names:
        guilds = {r.guild_id: bot.get_guild(r.guild_id) for r in rows}
        channels = {r.channel_id: bot.get_channel(r.channel_id) for r in rows}
        users = {r.trigger_author_id: bot.get_user(r.trigger_author_id) for r in rows}
        return (
            {i: g.name if g is not None else None for i, g in guilds.items()},
            {i: getattr(c, "name", None) for i, c in channels.items()},
            {i: (u.global_name or u.name) if u is not None else None for i, u in users.items()},
        )

    return await asyncio.wrap_future(bot.submit(collect()))


def _entry_json(row: AIMessageLog, names: Names, bases: dict[str, str]) -> dict[str, Any]:
    guilds, channels, users = names
    return {
        "id": str(row.id),
        "at": row.at.isoformat(),
        "guild_id": str(row.guild_id),
        "guild_name": guilds.get(row.guild_id),
        "channel_id": str(row.channel_id),
        "channel_name": channels.get(row.channel_id),
        "user_id": str(row.trigger_author_id),
        "user_name": users.get(row.trigger_author_id),
        "kind": row.kind,
        "trigger_content": row.trigger_content,
        "reply_content": row.reply_content,
        "reply_message_id": None if row.reply_message_id is None else str(row.reply_message_id),
        "outcome": row.outcome,
        "reply_deleted_at": None if row.reply_deleted_at is None else row.reply_deleted_at.isoformat(),
        "failure_kind": row.failure_kind,
        "sent_requests": row.sent_requests,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "duration_ms": row.duration_ms,
        "config_version": row.config_version,
        "base_version": bases.get(row.config_version) if row.config_version is not None else None,
        "tool_calls": row.tool_calls,
    }


async def entries_json(rows: list[AIMessageLog]) -> list[dict[str, Any]]:
    """`/logs` 的紀錄格式；其他頁面要列對話紀錄時共用。"""
    versions = {r.config_version for r in rows if r.config_version is not None}
    bases = await run_db(lambda: config_version.base_versions(sqldb.session, versions))
    names = await _names(rows)
    return [_entry_json(r, names, bases) for r in rows]


async def _entry_response(row: AIMessageLog) -> dict[str, Any]:
    return (await entries_json([row]))[0]


@router.get("/logs")
async def list_logs(guild_id: str | None = None, user_id: str | None = None, offset: Annotated[int, Query(ge=0)] = 0):
    gid, uid = _optional_id(guild_id), _optional_id(user_id)
    # _parse_id 放行到 2^64-1，但欄位是 signed bigint，超出範圍的值 PostgreSQL 會報錯；那樣的 ID 不會有紀錄
    if (gid is not None and gid > BIGINT_MAX) or (uid is not None and uid > BIGINT_MAX):
        return {"entries": [], "has_next": False}
    rows = await run_db(lambda: log.list_page(sqldb.session, guild_id=gid, user_id=uid, offset=offset))
    page = rows[: log.PAGE_SIZE]
    return {"entries": await entries_json(page), "has_next": len(rows) > log.PAGE_SIZE}


async def _delete_message(channel_id: int, message_id: int) -> None:
    """在 bot loop 刪除訊息；頻道或訊息已不存在算成功。"""
    bot = sclient.bot
    assert bot is not None
    try:
        # 已封存的討論串不在快取裡，要 fetch
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        await channel.get_partial_message(message_id).delete()  # type: ignore[union-attr]
    except discord.NotFound:
        return
    except discord.Forbidden:
        raise DashboardError(403, "bot_forbidden") from None
    except discord.HTTPException:
        raise DashboardError(502, "delete_failed") from None


def _get_row(log_id: int) -> AIMessageLog:
    row = log.get(log_id) if log_id <= BIGINT_MAX else None
    if row is None:
        raise DashboardError(404, "log_not_found")
    return row


@router.delete("/logs/{log_id}/reply")
async def delete_reply(log_id: str):
    lid = _parse_id(log_id)
    row = await run_db(lambda: _get_row(lid))
    if row.reply_message_id is None:
        raise DashboardError(409, "no_reply")
    if row.reply_deleted_at is not None:
        return await _entry_response(row)
    bot = sclient.bot
    if bot is None or not bot.is_ready():
        raise DashboardError(503, "bot_unavailable")
    message_id = row.reply_message_id
    await asyncio.wrap_future(bot.submit(_delete_message(row.channel_id, message_id)))

    def mark() -> AIMessageLog:
        log.mark_reply_deleted(lid)
        return _get_row(lid)

    return await _entry_response(await run_db(mark))
