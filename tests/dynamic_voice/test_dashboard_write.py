"""動態語音後台 T-02：選項與大廳的新增、修改、移除。"""

from __future__ import annotations

import pytest

from tests.dynamic_voice.dashboard_helpers import (
    LOBBY,
    TEXT_CHANNEL,
    URL,
    client,  # noqa: F401  (fixture)
)
from tests.helpers.dashboard_auth import FRONTEND
from tests.helpers.dashboard_guilds import g
from tests.helpers.dashboard_notifies import GUILD_ID

pytestmark = pytest.mark.usefixtures("dashboard_env")


class TestWrite:
    def put(self, client, values, original=None):
        return client.put(URL, json={"values": values, "original": original}, headers={"Origin": FRONTEND})

    def delete(self, client, original):
        return client.request("DELETE", URL, json={"original": original}, headers={"Origin": FRONTEND})

    def row(self, client):
        return client.repo.get_dynamic_voice_lobby_fresh(GUILD_ID)

    def cache_keys(self, client):
        return set(client.repo.cache.dynamic_voice_lobby.raw())

    def test_create_takes_effect_in_cache(self, client):
        res = self.put(client, {"channel_id": str(LOBBY), "template": "  {member} 的房間 "})
        assert res.status_code == 200
        assert res.json()["lobby"]["template"] == "{member} 的房間"
        assert res.json()["lobby"]["channel"]["name"] == "大廳"
        assert self.row(client).default_room_name == "{member} 的房間"  # 正規化後才寫入
        assert self.cache_keys(client) == {LOBBY}

    @pytest.mark.parametrize("cid", [str(TEXT_CHANNEL)])
    def test_rejects_non_voice_or_unknown_channel(self, client, cid):
        res = self.put(client, {"channel_id": cid, "template": None})
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_request"
        assert self.row(client) is None

    def test_delete(self, client):
        client.repo.add_dynamic_voice_lobby(GUILD_ID, LOBBY, "a")
        assert self.delete(client, {"channel_id": str(LOBBY), "template": "a"}).status_code == 200
        assert self.row(client) is None
        assert self.cache_keys(client) == set()

    def test_no_permission(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", 0)]
        assert self.put(client, {"channel_id": str(LOBBY), "template": None}).status_code == 403
        assert self.delete(client, {"channel_id": str(LOBBY), "template": None}).status_code == 403
        assert self.row(client) is None
