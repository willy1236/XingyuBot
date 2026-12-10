"""動態語音大廳：
GET    /dashboard/guilds/{id}/dynamic-voice          大廳一覽
GET    /dashboard/guilds/{id}/dynamic-voice/options  表單的頻道選項與登入者的 username
PUT    /dashboard/guilds/{id}/dynamic-voice          body `{values, original}`，original 為 null 是新增
DELETE /dashboard/guilds/{id}/dynamic-voice          body `{original}`

大廳與模板的欄位名稱統一為 `channel_id`、`template`，對應資料表的 `channel_id`、`default_room_name`。
修改與刪除用條件式寫入（WHERE 帶原始值），後到的一定被擋下並回 409 conflict；新增遇到已存在回 409 already_exists。
寫入與驗證在 `starDiscord.setting_changes.dynamic_voice`，與 AI 提案共用。
"""

from dataclasses import asdict

import discord
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from starDiscord.setting_changes import dynamic_voice as lobby_service
from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists
from starlib import sqldb
from starlib.dynamic_voice import lobby_permission_issues, normalize_room_template, room_template_too_long

from .access import on_guild, on_guild_async, require_guild_access
from .conflict import Conflict
from .db import run_db
from .errors import DashboardError
from .session import DiscordSessionInfo, require_session

router = APIRouter(prefix="/dashboard")


def _permission_issues(channel: discord.VoiceChannel) -> list[dict]:
    """bot 在該大廳缺少的權限，轉成 JSON 用的 dict；在 bot 的事件迴圈上呼叫。"""
    return [asdict(i) for i in lobby_permission_issues(channel)]


def lobby_view(guild: discord.Guild, channel_id: int, template: str | None) -> dict:
    """一覽用的大廳資料；在 bot 的事件迴圈上呼叫。

    `template` 是資料庫的原始值，不正規化：前端拿它當衝突比對的 original。
    """
    channel = guild.get_channel(channel_id)
    invalid: str | None = None
    if channel is None:
        invalid = "頻道不存在"
    elif channel.type != discord.ChannelType.voice:
        invalid = "不支援的頻道類型"

    category = getattr(channel, "category", None)
    return {
        "channel": {
            "id": str(channel_id),
            "name": channel.name if channel is not None else None,
            "category": category.name if category is not None else None,
            "invalid": invalid,
        },
        "template": template,
        "template_invalid": "超過 100 個字元的上限" if room_template_too_long(template) else None,
        "permission_issues": [] if invalid else _permission_issues(channel),
    }


async def lobby_response(guild_id: int, values: dict[str, str | None] | None) -> dict:
    """`{ lobby }`：values 為 None 時 lobby 是 null。"""
    if values is None:
        return {"lobby": None}
    channel_id, template = int(values["channel_id"]), values["template"]  # pyright: ignore[reportArgumentType]
    return {"lobby": await on_guild(guild_id, lambda guild: lobby_view(guild, channel_id, template))}


@router.get("/guilds/{guild_id}/dynamic-voice")
async def get_dynamic_voice(guild_id: int = Depends(require_guild_access)):
    return await lobby_response(guild_id, await run_db(lambda: lobby_service.current(guild_id)))


class LobbyValues(BaseModel):
    #: Discord ID 用字串
    channel_id: str
    template: str | None = None


class PutBody(BaseModel):
    values: LobbyValues
    #: 打開表單時看到的值；null 表示新增
    original: LobbyValues | None = None


class DeleteBody(BaseModel):
    original: LobbyValues


def _channel_id(raw: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise DashboardError(400, "invalid_request") from None


def _original(values: LobbyValues) -> dict[str, str | None]:
    """打開表單時的值；template 保持原樣（要和資料庫的原始值比對，不能正規化）。"""
    return {"channel_id": str(_channel_id(values.channel_id)), "template": values.template}


def _options(guild: discord.Guild, user_id: int) -> dict:
    """在 bot 的事件迴圈上呼叫。username 與 bot 開房時代入 `{member}` 的值同一個來源（member.name）。"""
    member = guild.get_member(user_id)
    return {
        "channels": [
            {
                "id": str(c.id),
                "name": c.name,
                "category": c.category.name if c.category is not None else None,
                "permission_issues": _permission_issues(c),
            }
            for c in guild.voice_channels
            if c.id not in sqldb.cache.dynamic_voice_room
        ],
        "username": member.name if member is not None else None,
    }


@router.get("/guilds/{guild_id}/dynamic-voice/options")
async def get_dynamic_voice_options(
    guild_id: int = Depends(require_guild_access), info: DiscordSessionInfo = Depends(require_session)
):
    return await on_guild(guild_id, lambda guild: _options(guild, int(info.discord_user_id)))


def _to_dashboard_error(e: SettingError) -> DashboardError:
    if isinstance(e, SettingConflict):
        return Conflict(e.current).to_error()
    if isinstance(e, SettingExists):
        return DashboardError(409, "already_exists", current=e.current)
    return DashboardError(400, e.code, field=e.field)


@router.put("/guilds/{guild_id}/dynamic-voice")
async def put_dynamic_voice(body: PutBody, guild_id: int = Depends(require_guild_access)):
    channel_id = _channel_id(body.values.channel_id)
    template = normalize_room_template(body.values.template)
    original = None if body.original is None else _original(body.original)
    values = {"channel_id": str(channel_id), "template": template}
    try:
        # 樣板長度不需要 bot：先擋，bot 不可用時仍回 400
        lobby_service.check_template(template)
        await on_guild_async(guild_id, lambda guild: lobby_service.save(guild, values, original))
    except SettingError as e:
        raise _to_dashboard_error(e) from None
    return await lobby_response(guild_id, values)


@router.delete("/guilds/{guild_id}/dynamic-voice")
async def delete_dynamic_voice(body: DeleteBody, guild_id: int = Depends(require_guild_access)):
    original = _original(body.original)
    try:
        await on_guild_async(guild_id, lambda guild: lobby_service.remove(guild, original))
    except SettingError as e:
        raise _to_dashboard_error(e) from None
    return {"ok": True}
