"""實況主後台的頻道端點（W-01）：頻道清單、單一頻道、channel_forbidden 與 forward_access（真實 PostgreSQL）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starlib.database import TwitchBotJoinChannel
from starServer.dashboard import channels
from starServer.dashboard.channel_health import ChannelHealth
from starServer.dashboard.session import SessionInfo, TwitchIdentity
from tests.helpers.dashboard_auth import make_app, make_twitch_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

CHANNEL_ID = "777"
HEALTH = ChannelHealth("partial", ("not_mod",), ("follow_response", "follow_forward"))


@pytest.fixture(autouse=True)
def _channels_db(monkeypatch, repo):
    monkeypatch.setattr(channels, "sqldb", repo)
    existing = repo.session.get(TwitchBotJoinChannel, int(CHANNEL_ID))
    if existing is not None:
        repo.session.delete(existing)
        repo.session.flush()


@pytest.fixture(autouse=True)
def _health(monkeypatch):
    # health 的判定會打 Twitch 與 bot，內容由 test_channel_health 驗；這裡只驗端點帶出它
    async def fake(twitch_id: int) -> ChannelHealth:
        return HEALTH

    monkeypatch.setattr(channels, "channel_health", fake)


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    return c


class TestListChannels:
    def test_twitch_session_lists_own_channel_with_state(self, repo):
        repo.add(TwitchBotJoinChannel(twitch_id=int(CHANNEL_ID), state="enabled"))
        sid = make_twitch_session(repo, twitch_id=CHANNEL_ID)

        r = client_for(sid).get("/dashboard/channels")

        assert r.status_code == 200
        assert r.json() == {
            "channels": [
                {
                    "id": CHANNEL_ID,
                    "login": "streamer",
                    "name": "Streamer",
                    "avatar_url": f"https://static-cdn.jtvnw.net/{CHANNEL_ID}.png",
                    "role": "owner",
                    "state": "enabled",
                }
            ]
        }


class TestGetChannel:
    def test_other_channel_is_forbidden(self, repo):
        sid = make_twitch_session(repo, twitch_id=CHANNEL_ID)

        r = client_for(sid).get("/dashboard/channels/888")

        assert r.status_code == 403 and r.json() == {"error": "channel_forbidden"}


def _info(login_method: str, discord_user_id: str | None) -> SessionInfo:
    return SessionInfo(
        "sid", discord_user_id, "n", None, login_method=login_method, twitch=TwitchIdentity("1", "l", "n", None)
    )


@pytest.mark.parametrize(
    ("login_method", "discord_user_id", "expected"),
    [
        ("twitch", None, "need_domalyze"),
        ("domalyze", "1", "ok"),
    ],
)
def test_forward_access(login_method, discord_user_id, expected):
    assert channels.forward_access(_info(login_method, discord_user_id), "owner") == expected
    assert channels.forward_access(_info(login_method, discord_user_id), "mod") == "mod"
