"""A-12：`starDiscord.setting_changes.community` 的 `create`／`update`／`remove`／`current`。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上；平台 API 與 YouTube 訂閱一律換成 `FakeApis`。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from starDiscord.setting_changes.errors import SettingConflict, SettingExists
from starlib import sqldb
from starlib.database import Community
from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.notify_fields import community_spec
from starlib.notify_settings import AccountInfo
from tests.helpers.dashboard_notifies import GUILD_ID, OK_CHANNEL, OK_ROLE
from tests.helpers.settings import settings_guild, tx_db  # noqa: F401  (fixture)
from tests.notifies.test_dashboard_community import FakeApis

TW = AccountInfo(P.Twitch, "100", "Foo", "foo")
YT = AccountInfo(P.Google, "UCaaaaaaaaaaaaaaaaaaaaaa", "頻道", "@chan")
TWITTER = AccountInfo(P.Twitter, "7", "Tw Name", "twname")
LIVE = community_spec(N.TwitchLive)
CLIP = community_spec(N.TwitchClip)
YOUTUBE = community_spec(N.Youtube)
TWEET = community_spec(N.TwitterTweet)
NEWS_CHANNEL = 15


@pytest.fixture
def service():
    from starDiscord.setting_changes import community

    return community


@pytest.fixture
def guild():
    return settings_guild()


@pytest.fixture
def apis(monkeypatch, tx_db):
    monkeypatch.setattr(
        sqldb, "get_websub_config", lambda *a: SimpleNamespace(callback_uri="https://cb", hub_secret="s")
    )
    return FakeApis(monkeypatch)


def fields(channel_id=OK_CHANNEL, role_id=None, message=None) -> dict:
    return {"channel_id": channel_id, "role_id": role_id, "message": message}


def row(repo, spec, account):
    found = repo.get_notify_community_fresh(spec.community_type, account.id, GUILD_ID)
    return None if found is None else (found.channel_id, found.role_id, found.message)


def pushes(apis) -> list:
    return [c for c in apis.calls if c[0] == "add_push"]


def add(repo, spec, account, channel_id=OK_CHANNEL, role_id=None, message=None):
    repo.insert_notify_communities(
        account.to_community(), [spec.community_type], GUILD_ID, channel_id, role_id, message
    )


class TestCreate:
    def test_writes_every_type_and_the_account(self, service, tx_db, apis, guild):
        result = asyncio.run(service.create(guild, TW, [LIVE, CLIP], fields(role_id=OK_ROLE, message="開台了")))

        assert result is None
        assert row(tx_db, LIVE, TW) == row(tx_db, CLIP, TW) == (OK_CHANNEL, OK_ROLE, "開台了")
        saved = tx_db.session.get(Community, (TW.id, P.Twitch))
        assert (saved.username, saved.display_name) == ("foo", "Foo")
        assert pushes(apis) == []

    def test_any_existing_raises_exists_and_writes_nothing(self, service, tx_db, apis, guild):
        add(tx_db, LIVE, TW, channel_id=NEWS_CHANNEL)

        with pytest.raises(SettingExists) as caught:
            asyncio.run(service.create(guild, TW, [LIVE, CLIP], fields()))

        assert list(caught.value.existing) == [LIVE.key]
        assert caught.value.current == {LIVE.key: {"channel_id": str(NEWS_CHANNEL), "role_id": None, "message": None}}
        assert row(tx_db, CLIP, TW) is None
        assert row(tx_db, LIVE, TW) == (NEWS_CHANNEL, None, None)

    def test_youtube_push_failure_keeps_setting(self, service, tx_db, apis, guild):
        apis.add_push_ok = False

        assert asyncio.run(service.create(guild, YT, [YOUTUBE], fields())) == "failed"
        assert row(tx_db, YOUTUBE, YT) == (OK_CHANNEL, None, None)


class TestUpdate:
    def test_stale_original_raises_conflict(self, service, tx_db, apis, guild):
        add(tx_db, LIVE, TW, channel_id=NEWS_CHANNEL)

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(service.update(guild, LIVE, TW.id, fields(role_id=OK_ROLE), fields()))

        assert caught.value.current == {"channel_id": str(NEWS_CHANNEL), "role_id": None, "message": None}
        assert row(tx_db, LIVE, TW) == (NEWS_CHANNEL, None, None)


class TestRemove:
    def test_stale_original_raises_conflict(self, service, tx_db, apis, guild):
        add(tx_db, LIVE, TW, channel_id=NEWS_CHANNEL)

        with pytest.raises(SettingConflict) as caught:
            asyncio.run(service.remove(guild, LIVE, TW.id, fields()))

        assert not caught.value.deleted
        assert row(tx_db, LIVE, TW) == (NEWS_CHANNEL, None, None)
