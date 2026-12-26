"""bot owner 營運入口的 AI 用量頁：用量統計與上限設定。

GET /dashboard/ops/ai/usage?day=YYYY-MM-DD                 某個台灣日期各伺服器的用量（預設今天），附整把 key 太平洋今天的呼叫次數
GET /dashboard/ops/ai/usage/{guild_id}/members?day=        該伺服器各成員的用量
GET /dashboard/ops/ai/config                               上限設定
PUT /dashboard/ops/ai/config                               body 四個欄位皆必填、1～2^31-1 的整數；寫入後立即生效

錯誤：403 not_bot_owner；400 invalid_request（day 格式、config 欄位）；400 invalid_id（guild_id 格式）。
名稱經 bot 快取讀取；bot 不在該伺服器、查不到使用者或 bot 未 ready 時為 null。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from sentry_bootstrap import ai_request
from starlib import sclient
from starlib.ai_chat import quota

from .db import run_db
from .errors import DashboardError
from .ops import require_bot_owner
from .ops_discord import _parse_id

router = APIRouter(prefix="/dashboard/ops/ai", dependencies=[Depends(ai_request), Depends(require_bot_owner)])

BIGINT_MAX = 2**63 - 1
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# strict：不接受 1.5、"3"、true 這類會被寬鬆轉型的值
Limit = Annotated[int, Field(strict=True, gt=0, le=quota.INT32_MAX)]


class ConfigBody(BaseModel):
    daily_token_limit: Limit
    per_minute_limit: Limit
    proactive_cooldown_seconds: Limit
    daily_call_limit: Limit


def _day(raw: str | None) -> date:
    if raw is None:
        return quota.nowtz().date()
    # date.fromisoformat 也接受 20261120 這類格式，先用 regex 限定 YYYY-MM-DD
    if not _DAY_RE.fullmatch(raw):
        raise DashboardError(400, "invalid_request")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise DashboardError(400, "invalid_request") from None


async def _names(lookup: str, ids: list[int]) -> dict[int, str | None]:
    """`lookup` 是 "guild" 或 "user"；在 bot loop 讀快取。"""
    bot = sclient.bot
    if bot is None or not ids or not bot.is_ready():
        return dict.fromkeys(ids)

    async def collect() -> dict[int, str | None]:
        if lookup == "guild":
            guilds = {i: bot.get_guild(i) for i in ids}
            return {i: g.name if g is not None else None for i, g in guilds.items()}
        users = {i: bot.get_user(i) for i in ids}
        return {i: (u.global_name or u.name) if u is not None else None for i, u in users.items()}

    return await asyncio.wrap_future(bot.submit(collect()))


def _usage_json(u: quota.Usage) -> dict[str, Any]:
    return {"calls": u.calls, "tokens": u.tokens, "limited": u.limited}


@router.get("/usage")
async def usage(day: str | None = None):
    d = _day(day)
    rows = await run_db(lambda: quota.usage_by_guild(d))
    names = await _names("guild", [u.id for u in rows])
    cfg, key = await run_db(lambda: (quota.read_config(), quota.read_key_usage()))
    return {
        "day": d.isoformat(),
        "key_usage": {"day": key.day.isoformat(), "calls": key.calls, "limit": cfg.daily_call_limit},
        "guilds": [
            {"id": str(u.id), "name": names[u.id], **_usage_json(u), "at_limit": u.tokens >= cfg.daily_token_limit}
            for u in rows
        ],
    }


@router.get("/usage/{guild_id}/members")
async def members_usage(guild_id: str, day: str | None = None):
    gid = _parse_id(guild_id)
    d = _day(day)
    # _parse_id 放行到 2^64-1，但欄位是 signed bigint，超出範圍的值 PostgreSQL 會報錯；那樣的伺服器不會有用量
    rows = await run_db(lambda: quota.usage_by_member(d, gid)) if gid <= BIGINT_MAX else []
    names = await _names("user", [u.id for u in rows if u.id != quota.PROACTIVE_USER_ID])
    return {
        "day": d.isoformat(),
        "members": [{"user_id": str(u.id), "name": names.get(u.id), **_usage_json(u)} for u in rows],
    }


@router.get("/config")
async def get_config():
    return asdict(await run_db(quota.read_config))


@router.put("/config")
async def put_config(body: ConfigBody):
    cfg = await run_db(lambda: quota.set_config(**body.model_dump()))
    return asdict(cfg)
