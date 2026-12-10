"""語音時數統計與自動禁言的寫入：網頁後台與 AI 提案共用。

`values`、`original` 與 `current` 回傳值用對外欄位名稱（見 `_COLUMNS`），都可以只帶部分欄位。
資料庫欄位為 NULL 或沒有設定列一律視為預設值。
"""

import asyncio

import discord

from starlib import sqldb
from starlib.auto_timeout import effective_setting, valid_seconds, valid_times
from starlib.exceptions import DataExistError

from .errors import SettingConflict, SettingError

#: 對外欄位 -> 資料表欄位
_COLUMNS = {
    "voice_time_counter": "voice_time_counter",
    "auto_timeout_enabled": "auto_timeout_enabled",
    "auto_timeout_times": "timeout_after_warning_times",
    "auto_timeout_seconds": "auto_timeout_seconds",
}


def current(guild_id: int) -> dict[str, bool | int]:
    """資料庫目前的有效設定（四個欄位）。同步 DB，不能直接在事件迴圈上呼叫。"""
    row = sqldb.get_guild_setting_fresh(guild_id)
    auto = effective_setting(row)
    return {
        "voice_time_counter": bool(row.voice_time_counter) if row is not None else False,
        "auto_timeout_enabled": auto.enabled,
        "auto_timeout_times": auto.times,
        "auto_timeout_seconds": auto.seconds,
    }


def validate(values: dict[str, bool | int], original: dict[str, bool | int]) -> None:
    """不碰 DB 與 Discord 的檢查。

    Raises:
        SettingError: 沒有要修改的欄位、values 的欄位沒有對應的 original，或數值超出範圍。
    """
    if not values or not values.keys() <= original.keys():
        raise SettingError("invalid_request", None, "沒有要修改的欄位")
    if "auto_timeout_times" in values and not valid_times(values["auto_timeout_times"]):
        raise SettingError("invalid_request", "auto_timeout_times", "次數要在 1～20 之間")
    if "auto_timeout_seconds" in values and not valid_seconds(values["auto_timeout_seconds"]):
        raise SettingError("invalid_request", "auto_timeout_seconds", "秒數要是整分鐘，介於 1 分鐘到 7 天")


async def save(guild: discord.Guild, values: dict[str, bool | int], original: dict[str, bool | int]) -> None:
    """只寫入、比對有帶的欄位。

    Raises:
        SettingError: 見 `validate`。
        SettingConflict: 目前的值與 `original` 不同；`current` 只含 `original` 有的欄位。
    """
    validate(values, original)
    guild_id = guild.id
    db_values = {_COLUMNS[k]: v for k, v in values.items()}
    db_original = {_COLUMNS[k]: v for k, v in original.items()}

    def conflict() -> SettingConflict:
        now = current(guild_id)
        return SettingConflict({k: now[k] for k in original})

    def write() -> None:
        try:
            if sqldb.get_guild_setting_fresh(guild_id) is None:
                # 沒有設定列等同全部預設值：original 與目前（預設）值一致才能新增，否則是別人改過
                now = current(guild_id)
                if any(now[k] != v for k, v in original.items()):
                    raise conflict()
                try:
                    sqldb.insert_guild_setting(guild_id, db_values)
                except DataExistError:
                    raise conflict() from None
            elif sqldb.update_guild_setting_if(guild_id, db_original, db_values) == 0:
                raise conflict()
            sqldb.refresh_voice_time_counter_cache()
        finally:
            sqldb.release_session()

    await asyncio.to_thread(write)
