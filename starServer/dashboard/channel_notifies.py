"""頻道通知的新增、修改、刪除：
PUT    /dashboard/guilds/{id}/channel-notifies/{notify_type}  body `{values, original}`，original 為 null 是新增
DELETE /dashboard/guilds/{id}/channel-notifies/{notify_type}  body `{original}`

修改與刪除用條件式寫入（WHERE 帶原始值），後到的一定被擋下並回 409 conflict；新增遇到已存在回 409 already_exists。
`values`、`original` 只含該種類用得到的欄位，沒打勾的欄位不比對也不動，指令設的值才不會讓比對永遠失敗。
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from starDiscord.setting_changes import notify_channels
from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists
from starlib.notify_fields import NotifySpec, parse_key

from .access import on_guild_async, require_guild_access
from .conflict import Conflict
from .errors import DashboardError
from .notify_input import parse_fields

router = APIRouter(prefix="/dashboard")


class PutBody(BaseModel):
    #: 表單欄位值；Discord ID 用字串
    values: dict[str, str | None]
    #: 打開表單時看到的值；null 表示新增
    original: dict[str, str | None] | None = None


class DeleteBody(BaseModel):
    original: dict[str, str | None]


def _spec(notify_type: str) -> NotifySpec:
    try:
        spec = parse_key(notify_type)
    except KeyError:
        raise DashboardError(400, "invalid_request") from None
    if spec.kind != "channel":
        raise DashboardError(400, "invalid_request")
    return spec


def _http_error(exc: SettingError) -> DashboardError:
    if isinstance(exc, SettingConflict):
        return Conflict(exc.current).to_error()
    if isinstance(exc, SettingExists):
        return DashboardError(409, "already_exists", current=exc.current)
    if exc.code == "invalid_field":
        return DashboardError(400, exc.code, field=exc.field, reason=exc.reason)
    return DashboardError(400, exc.code, field=exc.field)


@router.put("/guilds/{guild_id}/channel-notifies/{notify_type}")
async def put_channel_notify(notify_type: str, body: PutBody, guild_id: int = Depends(require_guild_access)):
    spec = _spec(notify_type)
    values = parse_fields(spec, body.values, strict=False, blank_message_is_none=True)
    original = (
        None if body.original is None else parse_fields(spec, body.original, strict=True, blank_message_is_none=False)
    )
    try:
        await on_guild_async(guild_id, lambda guild: notify_channels.save(guild, spec, values, original))
    except SettingError as exc:
        raise _http_error(exc) from None
    return {"values": {k: None if v is None else str(v) for k, v in values.items()}}


@router.delete("/guilds/{guild_id}/channel-notifies/{notify_type}")
async def delete_channel_notify(notify_type: str, body: DeleteBody, guild_id: int = Depends(require_guild_access)):
    spec = _spec(notify_type)
    original = parse_fields(spec, body.original, strict=True, blank_message_is_none=False)
    try:
        await on_guild_async(guild_id, lambda guild: notify_channels.remove(guild, spec, original))
    except SettingError as exc:
        raise _http_error(exc) from None
    return {"ok": True}
