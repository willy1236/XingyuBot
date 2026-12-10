"""A-11：`starDiscord.setting_changes.notify_channels` 的 `save`／`remove`／`current`。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上；原值與結果用 `repo` 讀回。
"""

from __future__ import annotations

import asyncio

import pytest

from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists
from starlib.database import NotifyChannelType as T
from starlib.notify_fields import MESSAGE_MAX_LENGTH, channel_spec
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    LOCKED_ROLE,
    NO_HISTORY_CHANNEL,
    NO_SEND_CHANNEL,
    OK_CHANNEL,
    OK_ROLE,
    VOICE_CHANNEL,
)
from tests.helpers.settings import settings_guild, tx_db  # noqa: F401  (fixture)

ANNOUNCE = channel_spec(T.AllAnnouncements)
MEMBER_JOIN = channel_spec(T.MemberJoin)
WEATHER = channel_spec(T.WeatherForecast)
NEWS_CHANNEL = 15


@pytest.fixture
def service():
    from starDiscord.setting_changes import notify_channels

    return notify_channels


@pytest.fixture
def guild():
    return settings_guild()


def row(repo, spec):
    found = repo.get_notify_channel_fresh(GUILD_ID, spec.channel_type)
    return None if found is None else (found.channel_id, found.role_id, found.message)


class TestCurrent:
    def test_missing_is_none(self, service, tx_db):
        assert service.current(GUILD_ID, ANNOUNCE) is None

    def test_returns_used_fields_as_strings(self, service, tx_db):
        # MemberJoin 用不到身分組，指令設的值不列入
        tx_db.add_notify_channel(GUILD_ID, T.MemberJoin, OK_CHANNEL, OK_ROLE, "歡迎")

        assert service.current(GUILD_ID, MEMBER_JOIN) == {"channel_id": str(OK_CHANNEL), "message": "歡迎"}


class TestSave:
    def test_original_none_creates(self, service, tx_db, guild):
        result = asyncio.run(service.save(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": OK_ROLE}, None))

        assert result is None
        assert row(tx_db, ANNOUNCE) == (OK_CHANNEL, OK_ROLE, None)

    def test_create_existing_raises_exists_with_current(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL)

        with pytest.raises(SettingExists) as caught:
            asyncio.run(service.save(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": None}, None))

        assert caught.value.current == {"channel_id": str(NEWS_CHANNEL), "role_id": None}
        assert list(caught.value.existing) == []
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, None, None)

    def test_update_with_matching_original(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.MemberJoin, OK_CHANNEL, None, "舊的")

        asyncio.run(
            service.save(
                guild,
                MEMBER_JOIN,
                {"channel_id": NEWS_CHANNEL, "message": "新的"},
                {"channel_id": OK_CHANNEL, "message": "舊的"},
            )
        )

        assert row(tx_db, MEMBER_JOIN) == (NEWS_CHANNEL, None, "新的")

    def test_stale_original_raises_conflict(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL, OK_ROLE)

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(
                service.save(
                    guild,
                    ANNOUNCE,
                    {"channel_id": OK_CHANNEL, "role_id": None},
                    {"channel_id": OK_CHANNEL, "role_id": None},
                )
            )

        assert caught.value.current == {"channel_id": str(NEWS_CHANNEL), "role_id": str(OK_ROLE)}
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, OK_ROLE, None)

    def test_update_deleted_row_raises_conflict_deleted(self, service, tx_db, guild):
        with pytest.raises(SettingConflict) as caught:
            asyncio.run(
                service.save(
                    guild,
                    ANNOUNCE,
                    {"channel_id": OK_CHANNEL, "role_id": None},
                    {"channel_id": OK_CHANNEL, "role_id": None},
                )
            )

        assert caught.value.deleted
        assert row(tx_db, ANNOUNCE) is None

    @pytest.mark.parametrize(
        ("spec", "values", "field", "reason"),
        [
            (ANNOUNCE, {"channel_id": 999, "role_id": None}, "channel_id", "頻道不存在"),
            (ANNOUNCE, {"channel_id": VOICE_CHANNEL, "role_id": None}, "channel_id", "不支援的頻道類型"),
            (ANNOUNCE, {"channel_id": NO_SEND_CHANNEL, "role_id": None}, "channel_id", "bot 缺少 Send Messages"),
            (WEATHER, {"channel_id": NO_HISTORY_CHANNEL}, "channel_id", "bot 缺少 Read Message History"),
            (
                ANNOUNCE,
                {"channel_id": OK_CHANNEL, "role_id": LOCKED_ROLE},
                "role_id",
                "bot 無法 tag（未開啟「允許任何人提及」）",
            ),
            (
                MEMBER_JOIN,
                {"channel_id": OK_CHANNEL, "message": "x" * (MESSAGE_MAX_LENGTH + 1)},
                "message",
                "自訂文字不能超過 2000 字",
            ),
        ],
        ids=["missing", "voice", "no_send", "no_history", "locked_role", "long_message"],
    )
    def test_invalid_field_writes_nothing(self, service, tx_db, guild, spec, values, field, reason):
        with pytest.raises(SettingError) as caught:
            asyncio.run(service.save(guild, spec, values, None))

        assert type(caught.value) is SettingError
        assert (caught.value.code, caught.value.field, caught.value.reason) == ("invalid_field", field, reason)
        assert row(tx_db, spec) is None

    def test_update_is_validated_too(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL)

        with pytest.raises(SettingError, match="頻道不存在"):
            asyncio.run(
                service.save(
                    guild, ANNOUNCE, {"channel_id": 999, "role_id": None}, {"channel_id": OK_CHANNEL, "role_id": None}
                )
            )

        assert row(tx_db, ANNOUNCE) == (OK_CHANNEL, None, None)


class TestRemove:
    def test_matching_original_deletes(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)

        asyncio.run(service.remove(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": OK_ROLE}))

        assert row(tx_db, ANNOUNCE) is None

    def test_deleted_channel_can_still_be_removed(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, 999)

        asyncio.run(service.remove(guild, ANNOUNCE, {"channel_id": 999, "role_id": None}))

        assert row(tx_db, ANNOUNCE) is None

    def test_stale_original_raises_conflict(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL)

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(service.remove(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": None}))

        assert caught.value.current == {"channel_id": str(NEWS_CHANNEL), "role_id": None}
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, None, None)

    def test_already_deleted_raises_conflict_deleted(self, service, tx_db, guild):
        with pytest.raises(SettingConflict) as caught:
            asyncio.run(service.remove(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": None}))

        assert caught.value.deleted
