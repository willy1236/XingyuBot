"""個人區紀錄 /dashboard/personal/records/*（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starDiscord.cmds import task as voice_task
from starlib import sclient
from starlib.database import (
    UserModerate,
    VoiceTime,
    WarningType,
)
from starlib.utils import nowtz
from starServer.dashboard import personal, personal_records, voice_ranking
from tests.helpers.accounts import OTHER_ID
from tests.helpers.dashboard_auth import USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

OWN = int(USER_ID)
OTHER = int(OTHER_ID)
HERE, GONE = 7001, 7002
NOW = nowtz().replace(microsecond=0)


class FakeGuild:
    id = HERE
    name = "快樂營"
    #: 目前在伺服器裡的成員
    members: set[int] = {OWN}

    def get_member(self, uid: int):
        return SimpleNamespace() if uid in self.members else None


class FakeBot:
    def __init__(self, ready: bool = True):
        self.ready = ready
        self._pool = ThreadPoolExecutor(max_workers=1)

    def is_ready(self):
        return self.ready

    def get_guild(self, gid: int):
        return FakeGuild() if gid == HERE else None

    def submit(self, coro):
        return self._pool.submit(asyncio.run, coro)


@pytest.fixture
def client(repo, dashboard_env, monkeypatch) -> TestClient:
    monkeypatch.setattr(personal_records, "sqldb", repo)
    monkeypatch.setattr(voice_ranking, "sqldb", repo)
    monkeypatch.setattr(voice_task, "voice_times", {})
    monkeypatch.setattr(FakeGuild, "members", {OWN})
    monkeypatch.setattr(sclient, "bot", FakeBot())

    async def no_identity(discord_id, *, create=True):
        return None

    monkeypatch.setattr(personal, "resolve_identity", no_identity)
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    make_session(repo)
    c.cookies.set("dashboard_session", "sid")
    return c


def get(client, kind, discord_id=OWN, **params):
    return client.get(f"/dashboard/personal/records/{kind}", params={"discord_id": discord_id, **params})


class TestScope:
    @pytest.mark.parametrize("kind", ["voice"])
    def test_other_discord_forbidden(self, client, kind):
        res = get(client, kind, OTHER)
        assert (res.status_code, res.json()) == (403, {"error": "no_permission"})


class TestVoice:
    def seed(self, repo):
        repo.session.add_all(
            [
                VoiceTime(discord_id=OWN, guild_id=GONE, total_minute=timedelta(minutes=5)),
                VoiceTime(discord_id=OWN, guild_id=HERE, total_minute=timedelta(hours=2, minutes=7, seconds=40)),
                VoiceTime(discord_id=OTHER, guild_id=HERE, total_minute=timedelta(hours=99)),
            ]
        )
        repo.session.commit()

    def test_ranking_hidden_after_leaving_guild(self, client, repo, monkeypatch):
        self.seed(repo)
        monkeypatch.setattr(FakeGuild, "members", set())
        item = get(client, "voice").json()["items"][0]
        assert (item["rank"], item["ranking_visible"]) == (2, False)


class TestWarnings:
    def seed(self, repo, count=1):
        for i in range(count):
            repo.session.add(
                UserModerate(
                    discord_id=OWN,
                    moderate_type=WarningType.Timeout if i == 0 else WarningType.Warning,
                    moderate_user=999,
                    create_guild=HERE if i % 2 == 0 else GONE,
                    create_time=NOW - timedelta(minutes=count - i),
                    reason=f"r{i}",
                    last_time=timedelta(hours=1) if i == 0 else None,
                    guild_only=True,
                )
            )
        repo.session.commit()

    def test_fields_without_moderator(self, client, repo):
        self.seed(repo, 2)
        body = get(client, "warnings").json()
        assert body["total"] == 2
        assert body["items"][0] == {
            "id": body["items"][0]["id"],
            "guild_name": None,
            "type": "warning",
            "at": (NOW - timedelta(minutes=1)).isoformat(),
            "reason": "r1",
            "duration_seconds": None,
        }
        assert body["items"][1]["type"] == "timeout" and body["items"][1]["duration_seconds"] == 3600
        assert body["items"][1]["guild_name"] == "快樂營"
