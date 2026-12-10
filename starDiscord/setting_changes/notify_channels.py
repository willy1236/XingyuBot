"""頻道通知的寫入服務：後台與對話提案共用同一套驗證與條件式寫入。

`values`、`original` 只含該種類用得到的欄位（`field_names(spec)`），ID 是 int；沒列出的欄位不比對也不寫。
寫入只丟 `errors` 的三種錯誤，其中帶的 `current` 與 `current()` 回傳值同格式。
"""

import asyncio
from collections.abc import Callable

import discord

from starlib import sqldb
from starlib.exceptions import DataExistError
from starlib.notify_fields import Fields, NotifySpec, field_names, fields_problem

from .errors import SettingConflict, SettingError, SettingExists


def current(guild_id: int, spec: NotifySpec) -> dict[str, str | None] | None:
    """目前的值，一律轉成字串；沒有這筆設定回 None。同步函式，在 thread 上呼叫。"""
    row = sqldb.get_notify_channel_fresh(guild_id, spec.channel_type)
    if row is None:
        return None
    return {name: None if (v := getattr(row, name)) is None else str(v) for name in field_names(spec)}


async def _off_loop(fn: Callable[[], None]) -> None:
    def run() -> None:
        try:
            fn()
        finally:
            sqldb.release_session()

    await asyncio.to_thread(run)


async def save(guild: discord.Guild, spec: NotifySpec, values: Fields, original: Fields | None) -> None:
    """`original` 為 None 是新增，否則資料庫目前的值等於它才修改。必須在 bot 的事件迴圈上呼叫。

    Raises:
        SettingError: `values` 的頻道、身分組或自訂文字無效。
        SettingExists: 新增時已設定過。
        SettingConflict: 修改時目前的值已不是 `original`。
    """
    if (problem := fields_problem(guild, spec, values)) is not None:
        raise SettingError("invalid_field", *problem)

    def write() -> None:
        if original is None:
            try:
                sqldb.insert_notify_channel(
                    guild.id,
                    spec.channel_type,
                    values["channel_id"],  # pyright: ignore[reportArgumentType]
                    values.get("role_id"),  # pyright: ignore[reportArgumentType]
                    values.get("message"),  # pyright: ignore[reportArgumentType]
                )
            except DataExistError:
                raise SettingExists(current(guild.id, spec)) from None
        elif sqldb.update_notify_channel_if(guild.id, spec.channel_type, original, values) == 0:
            raise SettingConflict(current(guild.id, spec))

    await _off_loop(write)


async def remove(guild: discord.Guild, spec: NotifySpec, original: Fields) -> None:
    """資料庫目前的值等於 `original` 才刪除；不驗證頻道，指向已刪除頻道的設定也能移除。

    Raises:
        SettingConflict: 目前的值已不是 `original`，或已被刪除。
    """

    def delete() -> None:
        if sqldb.delete_notify_channel_if(guild.id, spec.channel_type, original) == 0:
            raise SettingConflict(current(guild.id, spec))

    await _off_loop(delete)
