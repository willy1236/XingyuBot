"""伺服器管理後台 B-01：基本設定（語音時數開關與排行榜，假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starDiscord.cmds import task as voice_task
from starDiscord.setting_changes import server_settings
from starlib import sclient
from starlib.database import GuildSetting
from starServer.dashboard import voice_ranking
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_GUILD, g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/settings"
ALICE, BOB, LEFT = 8001, 8002, 8003


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.me = SimpleNamespace(guild_permissions=SimpleNamespace(moderate_members=True))
        self.members = {
            ALICE: SimpleNamespace(display_name="愛麗絲", display_avatar=SimpleNamespace(url="https://cdn/a.png")),
            BOB: SimpleNamespace(display_name="鮑伯", display_avatar=SimpleNamespace(url="https://cdn/b.png")),
        }

    def get_member(self, uid: int):
        return self.members.get(uid)


@pytest.fixture
def client(discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_GUILD)]
    monkeypatch.setattr(server_settings, "sqldb", repo)
    monkeypatch.setattr(voice_ranking, "sqldb", repo)
    monkeypatch.setattr(sclient, "bot", fake_bot(FakeGuild()))
    monkeypatch.setattr(voice_task, "voice_times", {})
    repo.cache.voice_time_counter.load([])
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    return c


def put(client, values: bool, original: bool):
    return put_fields(client, {"voice_time_counter": values}, {"voice_time_counter": original})


def put_fields(client, values: dict, original: dict):
    return client.put(URL, json={"values": values, "original": original}, headers={"Origin": FRONTEND})


class TestPut:
    def row(self, client):
        return client.repo.get_guild_setting_fresh(GUILD_ID)

    def test_enable_without_row_inserts_and_refreshes_cache(self, client):
        res = put(client, True, False)
        assert res.status_code == 200 and res.json()["voice_time_counter"] is True
        assert self.row(client).voice_time_counter is True
        assert GUILD_ID in client.repo.cache.voice_time_counter.raw()

    def test_conflict_when_changed_by_others(self, client):
        client.repo.add(GuildSetting(guild_id=GUILD_ID, timeout_after_warning_times=None, voice_time_counter=True))
        res = put(client, True, False)  # 打開表單時是關的，現在已被別人開了
        assert res.status_code == 409
        assert res.json()["error"] == "conflict" and res.json()["deleted"] is False
        assert res.json()["current"] == {"voice_time_counter": True}  # 只回 original 有帶的欄位

    def test_requires_manage_guild(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        assert put(client, True, False).status_code == 403
        assert self.row(client) is None


class TestAutoTimeout:
    def row(self, client):
        return client.repo.get_guild_setting_fresh(GUILD_ID)

    def test_enable_without_row_inserts(self, client):
        fields = {"auto_timeout_enabled": True, "auto_timeout_times": 2, "auto_timeout_seconds": 3600}
        original = {"auto_timeout_enabled": False, "auto_timeout_times": 3, "auto_timeout_seconds": 600}
        res = put_fields(client, fields, original)
        assert res.status_code == 200 and res.json()["auto_timeout_times"] == 2
        row = self.row(client)
        assert (row.auto_timeout_enabled, row.timeout_after_warning_times, row.auto_timeout_seconds) == (True, 2, 3600)

    def test_each_form_only_touches_its_own_fields(self, client):
        client.repo.add(
            GuildSetting(
                guild_id=GUILD_ID,
                timeout_after_warning_times=5,
                voice_time_counter=False,
                auto_timeout_enabled=True,
                auto_timeout_seconds=900,
            )
        )
        assert put(client, True, False).status_code == 200
        row = self.row(client)
        assert (
            row.voice_time_counter,
            row.timeout_after_warning_times,
            row.auto_timeout_enabled,
            row.auto_timeout_seconds,
        ) == (True, 5, True, 900)
        assert put_fields(client, {"auto_timeout_enabled": False}, {"auto_timeout_enabled": True}).status_code == 200
        assert self.row(client).voice_time_counter is True

    @pytest.mark.parametrize(
        "values,field",
        [
            ({"auto_timeout_times": 0}, "auto_timeout_times"),
            ({"auto_timeout_seconds": 59}, "auto_timeout_seconds"),
        ],
    )
    def test_range_validation(self, client, values, field):
        res = put_fields(client, values, {k: 3 for k in values})
        assert res.status_code == 400 and res.json()["field"] == field
        assert self.row(client) is None
