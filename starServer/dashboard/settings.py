"""基本設定區塊：
GET /dashboard/guilds/{id}/settings
    `{voice_time_counter, auto_timeout_enabled, auto_timeout_times, auto_timeout_seconds, permission_issues, leaderboard:[{member, minutes}]}`
PUT /dashboard/guilds/{id}/settings   body `{values, original}`，回傳同 GET

權限一律經 `require_section(Section.SETTINGS)`（Manage Server）。values、original 的欄位都可省略：只寫入、比對有帶的欄位，
values 裡的欄位 original 也要帶。修改用條件式寫入（WHERE 帶原始值），後到的一定被擋下並回 409 conflict。
資料庫欄位可為 NULL 或沒有設定列，一律視為預設值（語音時數統計關閉、自動禁言不啟用、3 次、10 分鐘），GET 回的是有效值。
寫入與驗證在 `starDiscord.setting_changes.server_settings`，與 AI 提案共用。
"""

from dataclasses import asdict

import discord
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from starDiscord.setting_changes import server_settings
from starDiscord.setting_changes.errors import SettingConflict, SettingError
from starlib.auto_timeout import moderate_members_issue

from .access import Section, on_guild, on_guild_async, require_section
from .conflict import Conflict
from .db import run_db
from .errors import DashboardError
from .voice_ranking import member_json, minutes, ranking

router = APIRouter(prefix="/dashboard")

LEADERBOARD_SIZE = 20


def _leaderboard(guild: discord.Guild) -> list[dict]:
    """排行榜前 N 名，在 bot 的事件迴圈上呼叫（見 voice_ranking）。"""
    return [
        {"member": member_json(guild, uid), "minutes": minutes(total)}
        for uid, total in ranking(guild.id)[:LEADERBOARD_SIZE]
    ]


async def _response(guild_id: int) -> dict:
    values = await run_db(lambda: server_settings.current(guild_id))

    def _read(guild: discord.Guild) -> tuple[list[dict], list[dict]]:
        issue = moderate_members_issue(guild)
        return _leaderboard(guild), [asdict(issue)] if issue else []

    leaderboard, issues = await on_guild(guild_id, _read)
    return {**values, "permission_issues": issues, "leaderboard": leaderboard}


@router.get("/guilds/{guild_id}/settings")
async def get_settings(guild_id: int = Depends(require_section(Section.SETTINGS))):
    return await _response(guild_id)


class SettingValues(BaseModel):
    voice_time_counter: bool | None = None
    auto_timeout_enabled: bool | None = None
    auto_timeout_times: int | None = None
    auto_timeout_seconds: int | None = None

    def provided(self) -> dict[str, bool | int]:
        """有帶的欄位（對外欄位名稱）"""
        return self.model_dump(exclude_none=True)


class PutBody(BaseModel):
    values: SettingValues
    #: 打開表單時看到的值
    original: SettingValues


def _to_dashboard_error(e: SettingError) -> DashboardError:
    if isinstance(e, SettingConflict):
        return Conflict(e.current).to_error()
    # 沒有指到特定欄位時回應不帶 field
    return DashboardError(400, e.code, **({} if e.field is None else {"field": e.field}))


@router.put("/guilds/{guild_id}/settings")
async def put_settings(body: PutBody, guild_id: int = Depends(require_section(Section.SETTINGS))):
    values = body.values.provided()
    original = body.original.provided()
    try:
        # 數值檢查不需要 bot：先擋，bot 不可用時仍回 400
        server_settings.validate(values, original)
        await on_guild_async(guild_id, lambda guild: server_settings.save(guild, values, original))
    except SettingError as e:
        raise _to_dashboard_error(e) from None
    return await _response(guild_id)
