"""伺服器管理後台 T-03：欄位對照、有效性判斷、存取檢查與通知一覽（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import (
    NotifyChannel,
    NotifyChannelType,
)
from starServer.dashboard import notifies
from tests.helpers.dashboard_auth import make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_GUILD, g
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    OK_CHANNEL,
    fake_bot,
    fake_guild,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


# ====== GET /dashboard/guilds/{id}/notifies ======
class TestNotifiesEndpoint:
    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        monkeypatch.setattr(notifies, "sqldb", repo)
        monkeypatch.setattr(sclient, "bot", fake_bot(fake_guild()))
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        return c

    def get(self, client: TestClient):
        return client.get(f"/dashboard/guilds/{GUILD_ID}/notifies")

    def test_other_guild_not_listed(self, client, repo):
        repo.add(NotifyChannel(guild_id=GUILD_ID + 1, notify_type=NotifyChannelType.JoinLog, channel_id=OK_CHANNEL))
        assert self.get(client).json()["channel_notifies"] == []

    def test_no_permission(self, client, discord_env):
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_GUILD)]
        res = self.get(client)
        assert (res.status_code, res.json()) == (403, {"error": "no_permission"})
