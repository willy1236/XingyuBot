"""伺服器管理後台 T-07：社群推播的帳號解析、設定服務、條件式寫入與端點。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from starDiscord.setting_changes import community
from starlib import notify_settings, sclient
from starlib.database import APIType, Community, CommunityCache, PushRecord
from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.exceptions import APINetworkError, FeatureNotConfiguredError, NotifyCommunityExistsError
from starlib.notify_settings import AccountInfo, LookupFailure, ParsedInput, parse_input
from starlib.utils import nowtz
from starServer.dashboard import community_notifies
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID, OK_CHANNEL, fake_bot, fake_guild

pytestmark = pytest.mark.usefixtures("dashboard_env")

TW = AccountInfo(P.Twitch, "100", "Foo", "foo")
YT = AccountInfo(P.Google, "UCaaaaaaaaaaaaaaaaaaaaaa", "頻道", "@chan")
OTHER_GUILD = GUILD_ID + 1


def fail_reason(platform, text) -> str:
    with pytest.raises(LookupFailure) as e:
        parse_input(platform, text)
    return e.value.reason


class TestParseInput:
    @pytest.mark.parametrize(
        "text",
        [
            "Foo",
            "https://twitch.tv/Foo",
        ],
    )
    def test_twitch(self, text):
        assert parse_input(P.Twitch, text) == ParsedInput("name", "foo")

    @pytest.mark.parametrize(
        "text",
        [
            "@chan_1",
            "https://www.youtube.com/@chan_1/videos?x=1",
        ],
    )
    def test_youtube_handle(self, text):
        assert parse_input(P.Google, text).kind == "name"
        assert parse_input(P.Google, text).value.lower() == "@chan_1"

    @pytest.mark.parametrize(
        "text",
        [
            "@foo",
            "https://twitter.com/Foo/status/1",
        ],
    )
    def test_twitter(self, text):
        assert parse_input(P.Twitter, text).value.lower() == "foo"

    @pytest.mark.parametrize(
        ("platform", "text"),
        [
            (P.Twitch, "bad name"),
            (P.Google, "https://www.youtube.com/watch?v=abc"),
        ],
    )
    def test_unsupported(self, platform, text):
        assert fail_reason(platform, text) == "unsupported_format"


class FakeApis:
    def __init__(self, monkeypatch):
        self.calls: list = []
        self.tw_user = SimpleNamespace(id=100, display_name="Foo", login="foo")
        self.tw_error: Exception | None = None
        self.yt_channel = SimpleNamespace(id=YT.id, snippet=SimpleNamespace(title="頻道", customUrl="@chan"))
        self.yt_error: Exception | None = None
        self.twitter_user = SimpleNamespace(id=7, fullName="Tw Name", userName="twname")
        self.twitter_error: Exception | None = None
        self.add_push_ok = True
        self.push_verified = True
        self.push_error: Exception | None = None
        times = (nowtz().replace(microsecond=0), nowtz().replace(microsecond=0) + timedelta(days=5))
        monkeypatch.setattr(
            notify_settings,
            "tw_api",
            SimpleNamespace(get_user=lambda v: self._tw("login", v), get_user_by_id=lambda v: self._tw("id", v)),
        )
        monkeypatch.setattr(notify_settings, "google_api", SimpleNamespace(get_channel=self._yt))
        monkeypatch.setattr(notify_settings, "cli_api", SimpleNamespace(get_user_details=self._twitter))
        monkeypatch.setattr(
            notify_settings,
            "yt_push",
            SimpleNamespace(
                add_push=self._add_push,
                get_push=lambda *a: self._get_push(times),
            ),
        )
        monkeypatch.setattr(notify_settings, "PUSH_VERIFY_WAIT", 0)
        self.times = times

    def _tw(self, kind, value):
        self.calls.append(("twitch", kind, value))
        if self.tw_error:
            raise self.tw_error
        return self.tw_user

    def _yt(self, channel_id=None, handle=None):
        self.calls.append(("youtube", channel_id, handle))
        if self.yt_error:
            raise self.yt_error
        return self.yt_channel

    def _twitter(self, value, strict=False):
        self.calls.append(("twitter", value, strict))
        if self.twitter_error:
            raise self.twitter_error
        return self.twitter_user

    def _add_push(self, *a):
        self.calls.append(("add_push", a[0]))
        return self.add_push_ok

    def _get_push(self, times):
        if self.push_error:
            raise self.push_error
        return SimpleNamespace(
            has_verify=self.push_verified, last_successful_verification=times[0], expiration_time=times[1]
        )


def http_error(status: int | None) -> APINetworkError:
    original = SimpleNamespace(response=SimpleNamespace(status_code=status)) if status else None
    return APINetworkError(original=original)  # pyright: ignore[reportArgumentType]


@pytest.fixture
def apis(monkeypatch, repo, dashboard_env):
    monkeypatch.setattr(notify_settings, "sqldb", repo)
    monkeypatch.setattr(community, "sqldb", repo)
    monkeypatch.setattr(community_notifies, "_resolved", {})
    return FakeApis(monkeypatch)


def notify_row(repo, notify_type, guild_id=GUILD_ID, community_id="100"):
    return repo.get_notify_community_fresh(notify_type, community_id, guild_id)


def cache_types(repo, community_id="100") -> set:
    repo.session.expire_all()
    return {
        c.notify_type
        for c in repo.session.exec(select(CommunityCache).where(CommunityCache.community_id == community_id)).all()
    }


class TestRepository:
    def test_insert_many_writes_all_three_tables(self, repo):
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive, N.TwitchClip], GUILD_ID, 5, 6, "hi", nowtz())
        assert (notify_row(repo, N.TwitchLive).channel_id, notify_row(repo, N.TwitchClip).role_id) == (5, 6)
        community = repo.session.get(Community, ("100", P.Twitch))
        assert (community.username, community.display_name) == ("foo", "Foo")
        assert cache_types(repo) == {N.TwitchLive, N.TwitchClip}
        assert len(repo.get_notify_community_list(N.TwitchLive, GUILD_ID)) == 1  # 指令 list 的 inner join 查得到

    def test_any_existing_blocks_whole_batch(self, repo):
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], GUILD_ID, 5, None, None, nowtz())
        with pytest.raises(NotifyCommunityExistsError) as e:
            repo.insert_notify_communities(
                TW.to_community(), [N.TwitchLive, N.TwitchVideo, N.TwitchClip], GUILD_ID, 9, None, None, nowtz()
            )
        assert e.value.notify_types == [N.TwitchLive]
        assert notify_row(repo, N.TwitchVideo) is None and notify_row(repo, N.TwitchClip) is None
        assert notify_row(repo, N.TwitchLive).channel_id == 5

    def test_other_guild_subscribed_is_not_a_conflict(self, repo):
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], OTHER_GUILD, 5, None, None, nowtz())
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], GUILD_ID, 6, None, None, nowtz())
        assert notify_row(repo, N.TwitchLive).channel_id == 6

    def test_delete_if_cleans_up(self, repo):
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], GUILD_ID, 5, None, None, nowtz())
        assert (
            repo.delete_notify_community_if(
                N.TwitchLive, "100", GUILD_ID, {"channel_id": 6, "role_id": None, "message": None}
            )
            == 0
        )
        assert (
            repo.delete_notify_community_if(
                N.TwitchLive, "100", GUILD_ID, {"channel_id": 5, "role_id": None, "message": None}
            )
            == 1
        )
        assert repo.session.get(Community, ("100", P.Twitch)) is None
        assert cache_types(repo) == set()


class TestCleanup:
    def test_other_guild_keeps_cache(self, repo):
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], GUILD_ID, 5, None, None, nowtz())
        repo.insert_notify_communities(TW.to_community(), [N.TwitchLive], OTHER_GUILD, 5, None, None, nowtz())
        repo.remove_notify_community(N.TwitchLive, "100", GUILD_ID)
        assert cache_types(repo) == {N.TwitchLive}
        assert repo.session.get(Community, ("100", P.Twitch)) is not None

    def test_youtube_push_record_removed_with_last_notify(self, repo):
        repo.insert_notify_communities(YT.to_community(), [N.Youtube], GUILD_ID, 5, None, None, nowtz())
        repo.session.merge(PushRecord(channel_id=YT.id))
        repo.session.commit()
        repo.remove_notify_community(N.Youtube, YT.id, GUILD_ID)
        assert repo.session.get(PushRecord, YT.id) is None
        assert repo.session.get(Community, (YT.id, P.Google)) is None


class TestSettingsService:
    def test_set_notify_on_existing_backfills_missing_cache(self, apis, repo):
        notify_settings.set_notify(TW, N.TwitchLive, GUILD_ID, 5, None, None)
        repo.session.exec(CommunityCache.__table__.delete())  # 舊的清理 bug 留下的狀態
        repo.session.commit()
        notify_settings.set_notify(TW, N.TwitchLive, GUILD_ID, 6, None, None)
        assert cache_types(repo) == {N.TwitchLive}

    def test_ensure_push_flows(self, apis, repo):
        # 沒有紀錄：訂閱並存下驗證時間，保留原有欄位
        repo.session.merge(PushRecord(channel_id=YT.id, secret="keep"))
        repo.session.commit()
        monkey_config = SimpleNamespace(callback_uri="https://cb", hub_secret="s")
        repo.get_websub_config = lambda *a: monkey_config
        assert notify_settings.ensure_youtube_push(YT.id) == "ok"
        record = repo.get_push_record(YT.id)
        assert record.expire_at == apis.times[1] and record.secret == "keep"
        # 仍有效：不再訂閱
        apis.calls.clear()
        assert notify_settings.ensure_youtube_push(YT.id) == "ok"
        assert apis.calls == []


class TestEndpoints:
    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, apis, monkeypatch) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        monkeypatch.setattr(sclient, "bot", fake_bot(fake_guild()))
        repo.get_websub_config = lambda *a: SimpleNamespace(callback_uri="https://cb", hub_secret="s")
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
        c.apis = apis  # pyright: ignore[reportAttributeAccessIssue]
        return c

    base = f"/dashboard/guilds/{GUILD_ID}/community-notifies"
    headers = {"Origin": FRONTEND}

    def resolve(self, client, platform="twitch", text="foo"):
        return client.post(f"{self.base}/resolve", json={"platform": platform, "input": text}, headers=self.headers)

    def create(self, client, types, values=None, platform="twitch", account_id="100"):
        values = values or {"channel_id": str(OK_CHANNEL)}
        body = {"platform": platform, "account_id": account_id, "notify_types": types, "values": values}
        return client.post(self.base, json=body, headers=self.headers)

    def put(self, client, key, account_id, values, original):
        return client.put(
            f"{self.base}/{key}/{account_id}", json={"values": values, "original": original}, headers=self.headers
        )

    def delete(self, client, key, account_id, original):
        return client.request(
            "DELETE", f"{self.base}/{key}/{account_id}", json={"original": original}, headers=self.headers
        )

    def test_update_and_delete_conflict(self, client):
        self.create(client, ["community:1"])
        client.repo.update_notify_community_if(
            N.TwitchLive, "100", GUILD_ID, {"channel_id": OK_CHANNEL}, {"channel_id": 15}
        )
        orig = {"channel_id": str(OK_CHANNEL), "role_id": None, "message": None}
        res = self.put(client, "community:1", "100", {"channel_id": str(OK_CHANNEL)}, orig)
        assert res.status_code == 409
        assert res.json() == {
            "error": "conflict",
            "deleted": False,
            "current": {"channel_id": "15", "role_id": None, "message": None},
        }
        assert self.delete(client, "community:1", "100", orig).json()["error"] == "conflict"
        assert notify_row(client.repo, N.TwitchLive) is not None

    def test_youtube_push_failure_keeps_notify(self, client):
        client.apis.add_push_ok = False
        res = self.create(client, ["community:2"], platform="youtube", account_id=YT.id)
        assert (res.status_code, res.json()) == (200, {"ok": True, "push": "failed"})
        assert notify_row(client.repo, N.Youtube, community_id=YT.id) is not None


def test_ensure_youtube_push_skips_subscription_without_websub_credential(monkeypatch):
    """缺 Google seq 4：不訂閱、不拋錯，視同成功；通知靠 seq 1 輪詢運作，呼叫端寫入後不會再失敗。"""
    subscribe = Mock()
    monkeypatch.setattr(notify_settings, "subscribe_youtube_push", subscribe)
    monkeypatch.setattr(notify_settings.sqldb, "get_push_record", lambda _: SimpleNamespace(is_expired=True))
    monkeypatch.setattr(
        notify_settings.sqldb, "get_websub_config", Mock(side_effect=FeatureNotConfiguredError(APIType.Google, 4))
    )
    monkeypatch.setattr(
        notify_settings.runtime, "is_configured", lambda api_type, seq=1: (api_type, seq) != (APIType.Google, 4)
    )

    assert notify_settings.ensure_youtube_push("UC-no-websub") == "ok"
    subscribe.assert_not_called()
