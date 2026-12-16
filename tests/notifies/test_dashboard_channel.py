"""伺服器管理後台 T-06：頻道通知的新增、修改、刪除與條件式寫入。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starDiscord.setting_changes import notify_channels
from starlib import sclient
from starlib.database import NotifyChannelType as T
from starlib.exceptions import DataExistError
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    NO_HISTORY_CHANNEL,
    OK_CHANNEL,
    OK_ROLE,
    fake_bot,
    fake_guild,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


class TestRepositoryMethods:
    def test_insert_does_not_overwrite(self, repo):
        repo.insert_notify_channel(GUILD_ID, T.AllAnnouncements, 1, 2)
        with pytest.raises(DataExistError):
            repo.insert_notify_channel(GUILD_ID, T.AllAnnouncements, 3, None)
        row = repo.get_notify_channel_fresh(GUILD_ID, T.AllAnnouncements)
        assert (row.channel_id, row.role_id) == (1, 2)

    def test_update_if_matches_null_and_value(self, repo):
        repo.add_notify_channel(GUILD_ID, T.MemberJoin, 1, None, None)
        assert (
            repo.update_notify_channel_if(
                GUILD_ID, T.MemberJoin, {"channel_id": 1, "message": None}, {"channel_id": 5, "message": "hi"}
            )
            == 1
        )
        # 原始值已不符
        assert (
            repo.update_notify_channel_if(GUILD_ID, T.MemberJoin, {"channel_id": 1, "message": None}, {"channel_id": 6})
            == 0
        )
        row = repo.get_notify_channel_fresh(GUILD_ID, T.MemberJoin)
        assert (row.channel_id, row.message) == (5, "hi")

    def test_delete_if(self, repo):
        repo.add_notify_channel(GUILD_ID, T.JoinLog, 1)
        assert repo.delete_notify_channel_if(GUILD_ID, T.JoinLog, {"channel_id": 2}) == 0
        assert repo.delete_notify_channel_if(GUILD_ID, T.JoinLog, {"channel_id": 1}) == 1
        assert repo.get_notify_channel_fresh(GUILD_ID, T.JoinLog) is None

    def test_voice_log_cache_follows(self, repo):
        repo.cache.voice_log.load({})
        repo.insert_notify_channel(GUILD_ID, T.VoiceLog, 1, 2)
        assert repo.cache.voice_log.get(GUILD_ID) == (1, 2)
        repo.update_notify_channel_if(
            GUILD_ID, T.VoiceLog, {"channel_id": 1, "role_id": 2}, {"channel_id": 3, "role_id": None}
        )
        assert repo.cache.voice_log.get(GUILD_ID) == (3, None)
        repo.delete_notify_channel_if(GUILD_ID, T.VoiceLog, {"channel_id": 3, "role_id": None})
        assert repo.cache.voice_log.get(GUILD_ID) is None


class TestEndpoints:
    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        monkeypatch.setattr(notify_channels, "sqldb", repo)
        monkeypatch.setattr(sclient, "bot", fake_bot(fake_guild()))
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
        return c

    def url(self, key: str) -> str:
        return f"/dashboard/guilds/{GUILD_ID}/channel-notifies/{key}"

    def put(self, client, key, values, original=None):
        return client.put(self.url(key), json={"values": values, "original": original}, headers={"Origin": FRONTEND})

    def delete(self, client, key, original):
        return client.request("DELETE", self.url(key), json={"original": original}, headers={"Origin": FRONTEND})

    def row(self, client, t):
        return client.repo.get_notify_channel_fresh(GUILD_ID, t)

    def test_create(self, client):
        res = self.put(
            client, "channel:1", {"channel_id": str(OK_CHANNEL), "role_id": str(OK_ROLE), "message": "ignored"}
        )
        assert res.status_code == 200
        row = self.row(client, T.AllAnnouncements)
        assert (row.channel_id, row.role_id, row.message) == (OK_CHANNEL, OK_ROLE, None)  # 沒打勾的欄位不寫

    def test_update_keeps_unused_role(self, client):
        # 指令替天氣預報設了身分組，網頁存檔後仍在
        client.repo.add_notify_channel(GUILD_ID, T.WeatherForecast, OK_CHANNEL, OK_ROLE)
        res = self.put(client, "channel:4", {"channel_id": "15"}, {"channel_id": str(OK_CHANNEL)})
        assert res.status_code == 200
        row = self.row(client, T.WeatherForecast)
        assert (row.channel_id, row.role_id) == (15, OK_ROLE)

    def test_update_conflict(self, client):
        client.repo.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)
        # 別人已改成 15
        client.repo.add_notify_channel(GUILD_ID, T.AllAnnouncements, 15, OK_ROLE)
        res = self.put(
            client,
            "channel:1",
            {"channel_id": str(NO_HISTORY_CHANNEL), "role_id": None},
            {"channel_id": str(OK_CHANNEL), "role_id": str(OK_ROLE)},
        )
        assert res.status_code == 409
        assert res.json() == {
            "error": "conflict",
            "deleted": False,
            "current": {"channel_id": "15", "role_id": str(OK_ROLE)},
        }
        assert self.row(client, T.AllAnnouncements).channel_id == 15

    @pytest.mark.parametrize(
        ("key", "values", "field"),
        [
            ("channel:1", {"channel_id": "999"}, "channel_id"),
        ],
    )
    def test_invalid_field_rejected(self, client, key, values, field):
        res = self.put(client, key, values)
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_field"
        assert res.json()["field"] == field
        assert res.json()["reason"]

    def test_requires_origin(self, client):
        res = client.put(self.url("channel:1"), json={"values": {"channel_id": str(OK_CHANNEL)}})
        assert res.status_code == 400
