"""社群推播的寫入服務：後台與 AI 提案共用。

`create`、`update`、`remove` 讀 Discord 快取做驗證，必須在 bot 的事件迴圈上呼叫；DB 與 YouTube 訂閱放 thread。
失敗只丟 `errors` 的型別。
"""

import asyncio
from collections.abc import Callable, Sequence

import discord

from starlib import notify_settings, sqldb
from starlib.database import NotifyCommunityType, PlatformType
from starlib.exceptions import NotifyCommunityExistsError
from starlib.notify_fields import Fields, NotifySpec, community_spec, field_names, fields_problem
from starlib.notify_settings import AccountInfo, PushResult

from .errors import SettingConflict, SettingError, SettingExists

PLATFORMS: dict[str, PlatformType] = {
    "twitch": PlatformType.Twitch,
    "youtube": PlatformType.Google,
    "twitter": PlatformType.Twitter,
}


async def _in_thread[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    def run() -> R:
        try:
            return fn(*args, **kwargs)
        finally:
            sqldb.release_session()

    return await asyncio.to_thread(run)


def current(guild_id: int, spec: NotifySpec, account_id: str) -> dict[str, str | None] | None:
    """目前的值（只含該種類用得到的欄位，ID 轉字串），不存在回 None。同步查 DB。"""
    row = sqldb.get_notify_community_fresh(spec.community_type, account_id, guild_id)
    if row is None:
        return None
    return {name: None if (value := getattr(row, name)) is None else str(value) for name in field_names(spec)}


def _validate(guild: discord.Guild, spec: NotifySpec, values: Fields) -> None:
    problem = fields_problem(guild, spec, values)
    if problem is not None:
        raise SettingError("invalid_field", *problem)


async def _push(spec: NotifySpec, account_id: str) -> PushResult | None:
    if spec.community_type != NotifyCommunityType.Youtube:
        return None
    return await _in_thread(notify_settings.ensure_youtube_push, account_id)


async def create(
    guild: discord.Guild, account: AccountInfo, specs: Sequence[NotifySpec], values: Fields
) -> PushResult | None:
    """新增同一個帳號的一或多種推播，任一種已存在就一筆都不寫入。"""
    # 自訂文字只在全部種類都用得到時才寫
    if not all(spec.has_message for spec in specs):
        values = {name: value for name, value in values.items() if name != "message"}
    _validate(guild, specs[0], values)

    def write() -> None:
        try:
            notify_settings.add_notifies(
                account,
                [spec.community_type for spec in specs],
                guild.id,
                values["channel_id"],  # pyright: ignore[reportArgumentType]
                values.get("role_id"),  # pyright: ignore[reportArgumentType]
                values.get("message"),  # pyright: ignore[reportArgumentType]
            )
        except NotifyCommunityExistsError as e:
            found = [spec for t in e.notify_types if (spec := community_spec(t)) is not None]
            raise SettingExists(
                {s.key: row for s in found if (row := current(guild.id, s, account.id)) is not None},
                [s.key for s in found],
            ) from None

    await _in_thread(write)
    # 一次新增的種類同平台，YouTube 只有一種
    return await _push(specs[0], account.id)


async def update(
    guild: discord.Guild, spec: NotifySpec, account_id: str, values: Fields, original: Fields
) -> PushResult | None:
    """目前的值等於 `original` 才寫入 `values`。"""
    _validate(guild, spec, values)

    def write() -> None:
        if sqldb.update_notify_community_if(spec.community_type, account_id, guild.id, original, values) == 0:
            raise SettingConflict(current(guild.id, spec, account_id))

    await _in_thread(write)
    return await _push(spec, account_id)


async def remove(guild: discord.Guild, spec: NotifySpec, account_id: str, original: Fields) -> None:
    def write() -> None:
        if sqldb.delete_notify_community_if(spec.community_type, account_id, guild.id, original) == 0:
            raise SettingConflict(current(guild.id, spec, account_id))

    await _in_thread(write)
