"""A-11：`starDiscord.setting_changes.notify_channels` 的 `save`／`remove`／`current`。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上；原值與結果用 `repo` 讀回。
"""

from __future__ import annotations

import asyncio

import pytest

from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists
from starlib.database import NotifyChannelType as T
from starlib.notify_fields import channel_spec
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    OK_CHANNEL,
    OK_ROLE,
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


class TestSave:
    def test_create_existing_raises_exists_with_current(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL)

        with pytest.raises(SettingExists) as caught:
            asyncio.run(service.save(guild, ANNOUNCE, {"channel_id": OK_CHANNEL, "role_id": None}, None))

        assert caught.value.current == {"channel_id": str(NEWS_CHANNEL), "role_id": None}
        assert list(caught.value.existing) == []
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, None, None)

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
        ],
        ids=["missing"],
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
    def test_deleted_channel_can_still_be_removed(self, service, tx_db, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, 999)

        asyncio.run(service.remove(guild, ANNOUNCE, {"channel_id": 999, "role_id": None}))

        assert row(tx_db, ANNOUNCE) is None
