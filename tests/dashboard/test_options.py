"""伺服器管理後台 T-04：選項 API 與衝突比對。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starServer.dashboard.conflict import Conflict, check_conflict
from tests.helpers.dashboard_auth import make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_GUILD, g
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    LOCKED_ROLE,
    MANAGED_ROLE,
    NO_HISTORY_CHANNEL,
    NO_SEND_CHANNEL,
    OK_CHANNEL,
    OK_ROLE,
    VOICE_CHANNEL,
    fake_bot,
    fake_guild,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


def guild_with_lists() -> SimpleNamespace:
    guild = fake_guild()
    channels = [guild.get_channel(i) for i in (OK_CHANNEL, VOICE_CHANNEL, NO_SEND_CHANNEL, NO_HISTORY_CHANNEL, 15)]
    for pos, c in enumerate(channels):
        c.position = pos
    roles = [guild.get_role(i) for i in (GUILD_ID, MANAGED_ROLE, LOCKED_ROLE, OK_ROLE)]
    for r in roles:
        r.color = SimpleNamespace(value=0xFF0000 if r.id == OK_ROLE else 0)
    guild.channels = channels
    guild.roles = roles
    return guild


class TestOptionsEndpoint:
    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        monkeypatch.setattr(sclient, "bot", fake_bot(guild_with_lists()))
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        return c

    def get(self, client: TestClient, notify_type: str):
        return client.get(f"/dashboard/guilds/{GUILD_ID}/options", params={"notify_type": notify_type})

    def test_only_valid_channels_and_roles(self, client):
        body = self.get(client, "channel:1").json()
        # 語音頻道、缺 Send Messages 的頻道不列；缺 Read Message History 的非定時通知仍可用
        assert [c["id"] for c in body["channels"]] == [str(OK_CHANNEL), str(NO_HISTORY_CHANNEL), "15"]
        assert body["channels"][0] == {"id": str(OK_CHANNEL), "name": "general", "type": "text"}
        assert body["channels"][2]["type"] == "news"
        # @everyone、managed、不可提及的身分組不列
        assert body["roles"] == [{"id": str(OK_ROLE), "name": "ping", "color": "#ff0000"}]

    def test_no_permission(self, client, discord_env):
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_GUILD)]
        res = self.get(client, "channel:1")
        assert (res.status_code, res.json()) == (403, {"error": "no_permission"})


class TestCheckConflict:
    def test_changed_value(self):
        c = check_conflict({"channel_id": 6, "role_id": 7}, {"channel_id": "5", "role_id": "7"})
        assert c == Conflict({"channel_id": "6", "role_id": "7"}) and not c.deleted

    def test_deleted(self):
        c = check_conflict(None, {"channel_id": "5"})
        assert c is not None and c.deleted and c.current is None
