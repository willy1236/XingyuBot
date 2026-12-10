"""A-14：`starDiscord/setting_changes/server_settings.py` 的 `save`／`current`。

`values`／`original` 與 `current` 回傳值用後台的欄位名稱（`voice_time_counter`、`auto_timeout_enabled`、
`auto_timeout_times`、`auto_timeout_seconds`）。讀寫走真的測試資料庫的全域 `sqldb`，結束時清掉該伺服器的資料。

後台行為不變由既有的 `tests/dashboard/test_settings.py` 守住。
"""

from __future__ import annotations

import asyncio

import discord
import pytest
from sqlalchemy import delete

from starlib import sqldb
from starlib.database import GuildSetting
from starlib.database.postgresql.cache import ListCache
from tests.ai_chat.fakes import make_bot, make_guild

DEFAULTS = {
    "voice_time_counter": False,
    "auto_timeout_enabled": False,
    "auto_timeout_times": 3,
    "auto_timeout_seconds": 600,
}
TIMES_REASON = "次數要在 1～20 之間"
SECONDS_REASON = "秒數要是整分鐘，介於 1 分鐘到 7 天"
NOTHING_REASON = "沒有要修改的欄位"


@pytest.fixture
def guild(monkeypatch):
    counters = ListCache()
    counters.load([])
    monkeypatch.setattr(sqldb.cache, "voice_time_counter", counters)
    g = make_guild(make_bot())
    g.me.guild_permissions = discord.Permissions.all()
    yield g
    sqldb.release_session()
    table = GuildSetting.__table__  # pyright: ignore[reportAttributeAccessIssue]
    with sqldb.engine.begin() as conn:
        conn.execute(delete(table).where(table.c.guild_id == g.id))


def service():
    from starDiscord.setting_changes import server_settings

    return server_settings


def save(guild, values: dict, original: dict):
    return asyncio.run(service().save(guild, values, original))


def current(guild) -> dict:
    try:
        return service().current(guild.id)
    finally:
        sqldb.release_session()


def seed(guild, **columns) -> None:
    sqldb.upsert_guild_setting(guild.id, columns)
    sqldb.release_session()


def has_row(guild) -> bool:
    try:
        return sqldb.get_guild_setting_fresh(guild.id) is not None
    finally:
        sqldb.release_session()


def test_current_without_row_is_defaults(guild):
    assert current(guild) == DEFAULTS


def test_current_null_columns_are_defaults(guild):
    seed(guild, voice_time_counter=None, timeout_after_warning_times=None, auto_timeout_seconds=None)

    assert current(guild) == DEFAULTS


def test_save_without_row_with_default_original_inserts(guild):
    save(guild, {"auto_timeout_times": 5}, {"auto_timeout_times": 3})

    assert current(guild) == DEFAULTS | {"auto_timeout_times": 5}


def test_save_without_row_with_non_default_original_conflicts(guild):
    from starDiscord.setting_changes.errors import SettingConflict

    with pytest.raises(SettingConflict) as caught:
        save(guild, {"auto_timeout_times": 5}, {"auto_timeout_times": 4})

    assert caught.value.current == {"auto_timeout_times": 3}
    assert not has_row(guild)


def test_save_updates_only_given_fields(guild):
    seed(guild, voice_time_counter=True, timeout_after_warning_times=7, auto_timeout_seconds=120)

    save(guild, {"auto_timeout_enabled": True}, {"auto_timeout_enabled": False})

    assert current(guild) == {
        "voice_time_counter": True,
        "auto_timeout_enabled": True,
        "auto_timeout_times": 7,
        "auto_timeout_seconds": 120,
    }


def test_save_sequential_single_fields_from_no_row(guild):
    for field, value in [
        ("voice_time_counter", True),
        ("auto_timeout_enabled", True),
        ("auto_timeout_times", 5),
        ("auto_timeout_seconds", 3600),
    ]:
        save(guild, {field: value}, {field: DEFAULTS[field]})

    assert current(guild) == {
        "voice_time_counter": True,
        "auto_timeout_enabled": True,
        "auto_timeout_times": 5,
        "auto_timeout_seconds": 3600,
    }


def test_save_stale_original_conflicts_with_current_of_original_fields(guild):
    from starDiscord.setting_changes.errors import SettingConflict

    seed(guild, timeout_after_warning_times=9)

    with pytest.raises(SettingConflict) as caught:
        save(guild, {"auto_timeout_times": 5}, {"auto_timeout_times": 3})

    assert caught.value.current == {"auto_timeout_times": 9}
    assert current(guild)["auto_timeout_times"] == 9


def test_save_refreshes_voice_time_counter_cache(guild):
    save(guild, {"voice_time_counter": True}, {"voice_time_counter": False})
    assert guild.id in sqldb.cache.voice_time_counter

    save(guild, {"voice_time_counter": False}, {"voice_time_counter": True})
    assert guild.id not in sqldb.cache.voice_time_counter


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("auto_timeout_times", 0, TIMES_REASON),
        ("auto_timeout_times", 21, TIMES_REASON),
        ("auto_timeout_seconds", 0, SECONDS_REASON),
        ("auto_timeout_seconds", 90, SECONDS_REASON),
        ("auto_timeout_seconds", 7 * 86400 + 60, SECONDS_REASON),
    ],
)
def test_save_out_of_range(guild, field, value, reason):
    from starDiscord.setting_changes.errors import SettingError

    with pytest.raises(SettingError) as caught:
        save(guild, {field: value}, {field: DEFAULTS[field]})

    err = caught.value
    assert type(err) is SettingError
    assert (err.code, err.field, err.reason) == ("invalid_request", field, reason)
    assert not has_row(guild)


@pytest.mark.parametrize(
    ("values", "original"),
    [
        ({}, {}),
        ({}, {"auto_timeout_times": 3}),
        ({"auto_timeout_times": 5}, {}),
        ({"auto_timeout_times": 5}, {"auto_timeout_seconds": 600}),
    ],
)
def test_save_nothing_to_change(guild, values, original):
    from starDiscord.setting_changes.errors import SettingError

    with pytest.raises(SettingError) as caught:
        save(guild, values, original)

    err = caught.value
    assert (err.code, err.field, err.reason) == ("invalid_request", None, NOTHING_REASON)
    assert not has_row(guild)
