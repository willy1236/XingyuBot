"""伺服器管理後台 T-05：範例內容產生器與預覽 API。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_GUILD, g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot, fake_guild

pytestmark = pytest.mark.usefixtures("dashboard_env")


class TestPreviewEndpoint:
    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        monkeypatch.setattr(sclient, "bot", fake_bot(fake_guild()))
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        return c

    def post(self, client: TestClient, body: dict):
        return client.post(f"/dashboard/guilds/{GUILD_ID}/preview", json=body, headers={"Origin": FRONTEND})

    def test_no_permission(self, client, discord_env):
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_GUILD)]
        res = self.post(client, {"notify_type": "channel:1"})
        assert (res.status_code, res.json()) == (403, {"error": "no_permission"})
