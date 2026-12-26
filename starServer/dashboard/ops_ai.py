"""bot owner 營運入口的 AI 部分：伺服器與頻道的 AI 開關、封鎖成員。

GET    /dashboard/ops/ai/guilds                          bot 所在的每個伺服器：AI 開關與已關閉的頻道
PUT    /dashboard/ops/ai/guilds/{guild_id}               body {enabled}：開關伺服器的 AI
GET    /dashboard/ops/ai/guilds/{guild_id}/channels      可開關 AI 的頻道（文字、語音、舞台、論壇）
PUT    /dashboard/ops/ai/guilds/{guild_id}/channels/{id} body {enabled}：開關單一頻道（含底下的討論串）
GET    /dashboard/ops/ai/blocks                          封鎖清單（新的在前）
PUT    /dashboard/ops/ai/blocks/{user_id}                body {note}：封鎖；已封鎖時只更新 note
DELETE /dashboard/ops/ai/blocks/{user_id}                解除封鎖（未封鎖也回 204）

寫入後立即生效：`starlib.ai_chat.access` 寫 DB 後同步更新 bot 讀的記憶體集合。

錯誤：403 not_bot_owner；400 invalid_id（ID 格式）；400 invalid_field（field=note，超過 200 字）；
404 bot_not_in_guild、404 channel_not_found（頻道不存在、不屬於該伺服器或類型不可選）；
503 bot_unavailable（bot 尚未 ready；GET /blocks 例外，名稱回 null）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import discord
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from sentry_bootstrap import ai_request
from starlib import sclient, sqldb
from starlib.ai_chat import access
from starlib.database import AIBlockedUser

from .access import on_guild
from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(ai_request), Depends(require_bot_owner)])

NOTE_MAX = 200
# `_parse_id` 放行到 2^64-1，但 `ai_blocked_user.user_id` 是 signed bigint
BIGINT_MAX = 2**63 - 1

# AI 觸發的頻道（`agent.ChatChannel`）本身或其討論串的父頻道可能是這些類型；公告頻道算文字頻道
CHANNEL_TYPES: dict[discord.ChannelType, str] = {
    discord.ChannelType.text: "text",
    discord.ChannelType.news: "text",
    discord.ChannelType.voice: "voice",
    discord.ChannelType.stage_voice: "stage",
    discord.ChannelType.forum: "forum",
}


class EnabledBody(BaseModel):
    enabled: bool


class BlockBody(BaseModel):
    note: str | None = None


def _channel_json(channel: Any) -> dict[str, Any]:
    return {
        "id": str(channel.id),
        "name": channel.name,
        "type": CHANNEL_TYPES[channel.type],
        "enabled": access.channel_enabled(channel.id),
    }


def _selectable(guild: discord.Guild) -> list[Any]:
    channels = [c for c in guild.channels if c.type in CHANNEL_TYPES]
    return sorted(channels, key=lambda c: (c.position, c.id))


def _guild_json(guild: discord.Guild) -> dict[str, Any]:
    return {
        "id": str(guild.id),
        "name": guild.name,
        "icon_url": guild.icon.url if guild.icon else None,
        "enabled": access.guild_enabled(guild.id),
        "disabled_channels": [
            {"id": str(c.id), "name": c.name} for c in _selectable(guild) if not access.channel_enabled(c.id)
        ],
    }


def _ready_bot() -> Any:
    bot = sclient.bot
    if bot is None or not bot.is_ready():
        raise DashboardError(503, "bot_unavailable")
    return bot


# ====== 伺服器與頻道 ======


@router.get("/guilds")
async def list_guilds():
    bot = _ready_bot()

    async def collect() -> list[dict[str, Any]]:
        return [_guild_json(g) for g in sorted(bot.guilds, key=lambda g: (g.name, g.id))]

    return {"guilds": await asyncio.wrap_future(bot.submit(collect()))}


@router.put("/guilds/{guild_id}")
async def set_guild(guild_id: str, body: EnabledBody):
    gid = _parse_id(guild_id)
    await on_guild(gid, lambda g: None)
    await run_db(lambda: access.set_guild_enabled(gid, body.enabled))
    return await on_guild(gid, _guild_json)


@router.get("/guilds/{guild_id}/channels")
async def list_channels(guild_id: str):
    gid = _parse_id(guild_id)
    return {"channels": await on_guild(gid, lambda g: [_channel_json(c) for c in _selectable(g)])}


def _selectable_channel(guild: discord.Guild, channel_id: int) -> Any:
    channel = guild.get_channel(channel_id)
    if channel is None or channel.type not in CHANNEL_TYPES:
        raise DashboardError(404, "channel_not_found")
    return channel


@router.put("/guilds/{guild_id}/channels/{channel_id}")
async def set_channel(guild_id: str, channel_id: str, body: EnabledBody):
    gid, cid = _parse_id(guild_id), _parse_id(channel_id)
    await on_guild(gid, lambda g: _selectable_channel(g, cid))
    await run_db(lambda: access.set_channel_enabled(gid, cid, body.enabled))
    return await on_guild(gid, lambda g: _channel_json(_selectable_channel(g, cid)))


# ====== 封鎖 ======


async def _user_names(user_ids: list[int]) -> dict[int, str]:
    """bot 快取裡的使用者名稱；bot 沒就緒或查不到的不列。"""
    bot = sclient.bot
    if bot is None or not bot.is_ready() or not user_ids:
        return {}

    async def lookup() -> dict[int, str]:
        users = {uid: bot.get_user(uid) for uid in user_ids}
        return {uid: u.display_name for uid, u in users.items() if u is not None}

    return await asyncio.wrap_future(bot.submit(lookup()))


def _block_json(row: AIBlockedUser, names: dict[int, str]) -> dict[str, Any]:
    return {
        "user_id": str(row.user_id),
        "name": names.get(row.user_id),
        "note": row.note,
        "blocked_at": row.blocked_at.isoformat(),
    }


@router.get("/blocks")
async def list_blocks():
    rows = await run_db(access.list_blocked)
    names = await _user_names([r.user_id for r in rows])
    return {"blocks": [_block_json(r, names) for r in rows]}


@router.put("/blocks/{user_id}")
async def block(user_id: str, body: BlockBody):
    uid = _parse_id(user_id)
    if uid > BIGINT_MAX:
        raise DashboardError(400, "invalid_id")
    note = (body.note or "").strip() or None
    if note is not None and len(note) > NOTE_MAX:
        raise DashboardError(400, "invalid_field", field="note", reason=f"備註不可超過 {NOTE_MAX} 字")

    def write() -> AIBlockedUser:
        access.set_blocked(uid, True, note)
        row = sqldb.session.get(AIBlockedUser, uid)
        assert row is not None
        return row

    row = await run_db(write)
    return _block_json(row, await _user_names([uid]))


@router.delete("/blocks/{user_id}", status_code=204)
async def unblock(user_id: str):
    uid = _parse_id(user_id)
    if uid <= BIGINT_MAX:
        await run_db(lambda: access.set_blocked(uid, False))
    return Response(status_code=204)
