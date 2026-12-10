"""動態語音大廳的寫入：網頁後台與 AI 提案共用。

`values`、`original` 與 `current` 的回傳值同一個形狀：`{"channel_id": str, "template": str | None}`。
`original.template` 是資料庫的原始值，不正規化，衝突比對才對得上。
大廳 cache 由 repository 方法同步，這裡不碰。
"""

import asyncio
from collections.abc import Callable

import discord

from starlib import sqldb
from starlib.dynamic_voice import normalize_room_template, room_template_too_long
from starlib.exceptions import DataExistError

from .errors import SettingConflict, SettingError, SettingExists


def current(guild_id: int) -> dict[str, str | None] | None:
    """資料庫目前的大廳，沒有設定回 None。同步 DB，不能直接在事件迴圈上呼叫。"""
    row = sqldb.get_dynamic_voice_lobby_fresh(guild_id)
    if row is None:
        return None
    return {"channel_id": str(row.channel_id), "template": row.default_room_name}


def check_template(template: str | None) -> None:
    """正規化後的房名樣板是否可用。"""
    if room_template_too_long(template):
        raise SettingError("invalid_request", "template", "超過 100 個字元的上限")


def check_lobby(guild: discord.Guild, channel_id: int) -> None:
    """必須是該伺服器的語音頻道，而且不是目前存在的動態房間。在 bot 的事件迴圈上呼叫。"""
    channel = guild.get_channel(channel_id)
    if channel is None:
        raise SettingError("invalid_request", "channel_id", "頻道不存在")
    if channel.type != discord.ChannelType.voice:
        raise SettingError("invalid_request", "channel_id", "不是語音頻道")
    if channel_id in sqldb.cache.dynamic_voice_room:
        raise SettingError("invalid_request", "channel_id", "這是目前存在的動態語音房間，不能當大廳")


async def save(guild: discord.Guild, values: dict[str, str | None], original: dict[str, str | None] | None) -> None:
    """新增（`original` 為 None）或修改大廳。在 bot 的事件迴圈上呼叫。

    Raises:
        SettingError: 樣板或頻道不合法。
        SettingExists: 新增時已有大廳。
        SettingConflict: 大廳與 `original` 不同或已被移除。
    """
    template = normalize_room_template(values["template"])
    check_template(template)
    channel_id = int(values["channel_id"])  # pyright: ignore[reportArgumentType]
    check_lobby(guild, channel_id)
    guild_id = guild.id

    def write() -> None:
        if original is None:
            try:
                sqldb.insert_dynamic_voice_lobby(guild_id, channel_id, template)
            except DataExistError:
                raise SettingExists(current(guild_id)) from None
            return
        new = {"channel_id": channel_id, "default_room_name": template}
        if sqldb.update_dynamic_voice_lobby_if(guild_id, _columns(original), new) == 0:
            raise SettingConflict(current(guild_id))

    await _off_loop(write)


async def remove(guild: discord.Guild, original: dict[str, str | None]) -> None:
    """移除大廳；大廳頻道已經不存在也能移除。

    Raises:
        SettingConflict: 大廳與 `original` 不同或已被移除。
    """
    guild_id = guild.id

    def delete() -> None:
        if sqldb.delete_dynamic_voice_lobby_if(guild_id, _columns(original)) == 0:
            raise SettingConflict(current(guild_id))

    await _off_loop(delete)


def _columns(values: dict[str, str | None]) -> dict[str, int | str | None]:
    """對外欄位轉成資料表欄位。"""
    return {"channel_id": int(values["channel_id"]), "default_room_name": values["template"]}  # pyright: ignore[reportArgumentType]


async def _off_loop(fn: Callable[[], None]) -> None:
    def run() -> None:
        try:
            fn()
        finally:
            sqldb.release_session()

    await asyncio.to_thread(run)
