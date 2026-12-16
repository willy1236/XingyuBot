"""動態語音後台 T-04、T-05：房間清單與清除空房。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starServer.dashboard import dynamic_voice_rooms
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot

pytestmark = pytest.mark.usefixtures("dashboard_env")

CREATOR = 7001
URL = f"/dashboard/guilds/{GUILD_ID}/dynamic-voice/rooms"


def http_error(cls, status: int, text: str = "error"):
    return cls(SimpleNamespace(status=status, reason=text), text)


class FakeRoom:
    def __init__(
        self, cid: int, name: str, members: int = 0, created_hour: int = 0, delete_error: Exception | None = None
    ):
        self.id = cid
        self.name = name
        self.members = [object()] * members
        self.created_at = datetime(2026, 11, 10, created_hour, tzinfo=UTC)
        self.delete_error = delete_error
        self.deleted = False

    async def delete(self, *, reason: str | None = None):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class FakeGuild:
    def __init__(self, cached: list[FakeRoom], uncached: list[FakeRoom] = (), fetch_error: Exception | None = None):
        self.id = GUILD_ID
        self.unavailable = False
        self._cached = {r.id: r for r in cached}
        self._uncached = {r.id: r for r in uncached}
        self.fetch_error = fetch_error
        self.members = {
            CREATOR: SimpleNamespace(display_name="建立者", display_avatar=SimpleNamespace(url="https://cdn/a.png"))
        }
        self.fetch_calls: list[int] = []

    def get_channel(self, cid: int):
        return self._cached.get(cid)

    def get_member(self, uid: int):
        return self.members.get(uid)

    async def fetch_channel(self, cid: int):
        self.fetch_calls.append(cid)
        if self.fetch_error is not None:
            raise self.fetch_error
        if cid in self._uncached:
            return self._uncached[cid]
        raise http_error(discord.NotFound, 404, "Unknown Channel")


@pytest.fixture
def client(discord_env, repo, dashboard_env, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
    monkeypatch.setattr(dynamic_voice_rooms, "sqldb", repo)
    repo.cache.dynamic_voice_room.load([])
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    c.monkeypatch = monkeypatch  # pyright: ignore[reportAttributeAccessIssue]
    return c


def use_guild(client, guild):
    client.monkeypatch.setattr(sclient, "bot", fake_bot(guild))


def add_record(client, cid: int, creator: int = CREATOR):
    client.repo.add_dynamic_voice(cid, creator, GUILD_ID)


class TestListRooms:
    def test_not_yet_in_gateway_cache_is_kept(self, client):
        # 剛開的房間：get_channel 還沒有，fetch_channel 找得到，紀錄不能刪
        use_guild(client, FakeGuild([], uncached=[FakeRoom(1, "新房間", 1)]))
        add_record(client, 1)
        assert [r["id"] for r in client.get(URL).json()["rooms"]] == ["1"]
        assert [r.channel_id for r in client.repo.get_dynamic_voice_rooms_fresh(GUILD_ID)] == [1]

    def test_unresolvable_channel_is_neither_shown_nor_removed(self, client):
        use_guild(client, FakeGuild([], fetch_error=http_error(discord.HTTPException, 500)))
        add_record(client, 1)
        assert client.get(URL).json() == {"rooms": []}
        assert [r.channel_id for r in client.repo.get_dynamic_voice_rooms_fresh(GUILD_ID)] == [1]

    def test_unavailable_guild_returns_503_and_keeps_records(self, client):
        """伺服器 unavailable 時快取與語音狀態都是空的：不能當成已刪除而刪紀錄"""
        guild = FakeGuild([])
        guild.unavailable = True
        use_guild(client, guild)
        add_record(client, 1)
        r = client.get(URL)
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert [x.channel_id for x in client.repo.get_dynamic_voice_rooms_fresh(GUILD_ID)] == [1]


class TestClearRooms:
    def post(self, client, ids):
        return client.post(f"{URL}/clear", json={"channel_ids": [str(i) for i in ids]}, headers={"Origin": FRONTEND})

    def remaining(self, client):
        return sorted(r.channel_id for r in client.repo.get_dynamic_voice_rooms_fresh(GUILD_ID))

    def results(self, res):
        return {r["id"]: r for r in res.json()["results"]}

    def test_clears_empty_and_skips_occupied(self, client):
        empty1, empty2, busy = FakeRoom(1, "空1"), FakeRoom(2, "空2"), FakeRoom(3, "有人", members=2)
        use_guild(client, FakeGuild([empty1, empty2, busy]))
        for r in (empty1, empty2, busy):
            add_record(client, r.id)
        res = self.post(client, [1, 2, 3])
        assert res.status_code == 200
        out = self.results(res)
        assert [out[k]["status"] for k in ("1", "2", "3")] == ["cleared", "cleared", "skipped_occupied"]
        assert (empty1.deleted, empty2.deleted, busy.deleted) == (True, True, False)
        assert self.remaining(client) == [3]
        assert 1 not in client.repo.cache.dynamic_voice_room

    def test_unavailable_guild_deletes_nothing(self, client):
        """unavailable 時語音狀態是空的，有人的房間也會看起來沒人：不能刪頻道也不能刪紀錄"""
        room = FakeRoom(1, "有人")
        guild = FakeGuild([room])
        guild.unavailable = True
        use_guild(client, guild)
        add_record(client, 1)
        r = self.post(client, [1])
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert room.deleted is False
        assert self.remaining(client) == [1]

    def test_not_a_dynamic_room_is_failed_and_untouched(self, client):
        other = FakeRoom(9, "一般頻道")
        use_guild(client, FakeGuild([other]))
        out = self.results(self.post(client, [9]))
        assert out["9"] == {"id": "9", "name": None, "status": "failed", "reason": "不是動態房間"}
        assert other.deleted is False

    def test_other_guild_room_is_rejected(self, client):
        other = FakeRoom(9, "別的伺服器的房間")
        use_guild(client, FakeGuild([other]))
        client.repo.add_dynamic_voice(9, CREATOR, GUILD_ID + 1)
        assert self.results(self.post(client, [9]))["9"]["status"] == "failed"
        assert other.deleted is False

    def test_requires_manage_channels(self, client):
        room = FakeRoom(1, "空房")
        use_guild(client, FakeGuild([room]))
        add_record(client, 1)
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", 0)]
        assert self.post(client, [1]).status_code == 403
        assert room.deleted is False
