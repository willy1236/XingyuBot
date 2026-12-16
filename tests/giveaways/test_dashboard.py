"""伺服器管理後台 G-01、G-02：抽獎清單、詳情、參加者與中獎者、提前結束與重抽（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from starlib import sclient
from tests.giveaways.dashboard_helpers import (
    LEFT,
    add_giveaway,
    client,  # noqa: F401  (fixture)
    join,
)
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/giveaways"


class TestList:
    def test_only_this_guild(self, client):
        add_giveaway(client, prize="別的伺服器", guild_id=GUILD_ID + 1)
        add_giveaway(client, prize="這裡")
        assert [r["prize_name"] for r in client.get(URL).json()["giveaways"]] == ["這裡"]

    def test_requires_manage_messages(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        r = client.get(URL)
        assert r.status_code == 403
        assert r.json()["error"] == "no_permission"


class TestDetail:
    def test_left_member_name_ignored_even_if_bot_knows_user(self, client):
        # 成員已離開本服，但 bot 在其他伺服器仍看得到使用者時，也不回名稱
        gw = add_giveaway(client)
        join(client, gw.id, LEFT)
        sclient.bot.get_user = lambda uid: SimpleNamespace(name="跨服名稱") if uid == LEFT else None
        left = client.get(f"{URL}/{gw.id}").json()["participants"][0]
        assert left["left"] is True
        assert left["name"] is None

    def test_other_guild_is_404(self, client):
        gw = add_giveaway(client, guild_id=GUILD_ID + 1)
        r = client.get(f"{URL}/{gw.id}")
        assert r.status_code == 404
        assert r.json()["error"] == "giveaway_not_found"
