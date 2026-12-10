"""A-13：`starDiscord/setting_changes/dynamic_voice.py` 的 `save`／`remove`／`current`。

`values`／`original` 與 `current` 回傳值同一個形狀：`{"channel_id": str, "template": str | None}`。
讀寫走真的測試資料庫的全域 `sqldb`（服務在 bot loop 上經 thread 寫入），結束時清掉該伺服器的資料。

後台行為不變由既有的 `tests/dynamic_voice/test_dashboard_write.py` 守住。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import discord
import pytest
from sqlalchemy import delete

from starlib import sqldb
from starlib.database import DynamicVoiceLobby
from starlib.database.postgresql.cache import DictCache, ListCache
from tests.ai_chat.fakes import make_bot, make_guild, next_id


@pytest.fixture
def rooms(monkeypatch) -> ListCache:
    """大廳與動態房間的記憶體快取換成這個測試專用的空快取。"""
    lobbies, room_ids = DictCache(), ListCache()
    lobbies.load({})
    room_ids.load([])
    monkeypatch.setattr(sqldb.cache, "dynamic_voice_lobby", lobbies)
    monkeypatch.setattr(sqldb.cache, "dynamic_voice_room", room_ids)
    return room_ids


def voice_channel(guild, name: str = "建立語音", cls=discord.VoiceChannel):
    ch = MagicMock(spec=cls)
    ch.id = next_id()
    ch.name = name
    ch.guild = guild
    ch.type = discord.ChannelType.voice if cls is discord.VoiceChannel else discord.ChannelType.text
    ch.mention = f"<#{ch.id}>"
    ch.category = None
    ch.permissions_for = MagicMock(return_value=discord.Permissions.all())
    guild._channels[ch.id] = ch
    return ch


@pytest.fixture
def guild(rooms):
    g = make_guild(make_bot())
    g.me.guild_permissions = discord.Permissions.all()
    yield g
    sqldb.release_session()
    table = DynamicVoiceLobby.__table__  # pyright: ignore[reportAttributeAccessIssue]
    with sqldb.engine.begin() as conn:
        conn.execute(delete(table).where(table.c.guild_id == g.id))


def service():
    from starDiscord.setting_changes import dynamic_voice

    return dynamic_voice


def values(channel, template: str | None = None) -> dict:
    return {"channel_id": str(channel.id), "template": template}


def save(guild, new: dict, original: dict | None):
    return asyncio.run(service().save(guild, new, original))


def remove(guild, original: dict):
    return asyncio.run(service().remove(guild, original))


def current(guild) -> dict | None:
    try:
        return service().current(guild.id)
    finally:
        sqldb.release_session()


def seed(guild, channel, template: str | None = None) -> dict:
    sqldb.add_dynamic_voice_lobby(guild.id, channel.id, template)
    sqldb.release_session()
    return values(channel, template)


def test_current_is_none_without_lobby(guild):
    assert current(guild) is None


def test_save_new_lobby_writes_db_and_cache(guild):
    channel = voice_channel(guild)

    save(guild, values(channel, "{member} 的房間"), None)

    assert current(guild) == values(channel, "{member} 的房間")
    assert channel.id in sqldb.cache.dynamic_voice_lobby


@pytest.mark.parametrize(("raw", "stored"), [("  房間  ", "房間"), ("   ", None), ("", None), (None, None)])
def test_save_normalizes_template(guild, raw, stored):
    channel = voice_channel(guild)

    save(guild, values(channel, raw), None)

    assert current(guild) == values(channel, stored)


def test_save_updates_existing_lobby(guild):
    old, new = voice_channel(guild), voice_channel(guild, "新大廳")
    original = seed(guild, old, "舊樣板")

    save(guild, values(new, "新樣板"), original)

    assert current(guild) == values(new, "新樣板")
    assert new.id in sqldb.cache.dynamic_voice_lobby
    assert old.id not in sqldb.cache.dynamic_voice_lobby


def assert_invalid(guild, new: dict, field: str, reason: str):
    from starDiscord.setting_changes.errors import SettingError

    with pytest.raises(SettingError) as caught:
        save(guild, new, None)
    err = caught.value
    assert type(err) is SettingError
    assert (err.code, err.field, err.reason) == ("invalid_request", field, reason)
    assert current(guild) is None


@pytest.mark.parametrize("template", ["字" * 101, "{member}" + "x" * 69])
def test_template_too_long(guild, template):
    assert_invalid(guild, values(voice_channel(guild), template), "template", "超過 100 個字元的上限")


def test_missing_channel(guild):
    assert_invalid(guild, {"channel_id": str(next_id()), "template": None}, "channel_id", "頻道不存在")


def test_not_a_voice_channel(guild):
    text_channel = voice_channel(guild, "文字", cls=discord.TextChannel)

    assert_invalid(guild, values(text_channel), "channel_id", "不是語音頻道")


def test_dynamic_room_cannot_be_lobby(guild, rooms):
    channel = voice_channel(guild)
    rooms.add(channel.id)

    assert_invalid(guild, values(channel), "channel_id", "這是目前存在的動態語音房間，不能當大廳")


def test_insert_when_already_set_raises_exists(guild):
    from starDiscord.setting_changes.errors import SettingExists

    theirs, mine = voice_channel(guild), voice_channel(guild)
    existing = seed(guild, theirs, "別人設的")

    with pytest.raises(SettingExists) as caught:
        save(guild, values(mine), None)

    assert caught.value.current == existing
    assert current(guild) == existing


def test_update_with_stale_original_raises_conflict(guild):
    from starDiscord.setting_changes.errors import SettingConflict

    channel = voice_channel(guild)
    original = seed(guild, channel, "打開時")
    now = seed(guild, channel, "後台改過")

    with pytest.raises(SettingConflict) as caught:
        save(guild, values(channel, "我要改的"), original)

    assert caught.value.current == now
    assert current(guild) == now


def test_update_after_removed_raises_conflict_deleted(guild):
    from starDiscord.setting_changes.errors import SettingConflict

    channel = voice_channel(guild)

    with pytest.raises(SettingConflict) as caught:
        save(guild, values(channel, "新"), values(channel, "舊"))

    assert caught.value.deleted
    assert current(guild) is None


def test_remove(guild):
    channel = voice_channel(guild)
    original = seed(guild, channel, "樣板")

    remove(guild, original)

    assert current(guild) is None
    assert channel.id not in sqldb.cache.dynamic_voice_lobby


def test_remove_with_stale_original_raises_conflict(guild):
    from starDiscord.setting_changes.errors import SettingConflict

    channel = voice_channel(guild)
    original = seed(guild, channel, "打開時")
    now = seed(guild, channel, "後台改過")

    with pytest.raises(SettingConflict) as caught:
        remove(guild, original)

    assert caught.value.current == now
    assert current(guild) == now


def test_remove_works_when_channel_is_gone(guild):
    channel = voice_channel(guild)
    original = seed(guild, channel)
    del guild._channels[channel.id]

    remove(guild, original)

    assert current(guild) is None
