"""Twitch seq 3 缺少時：用到實況主 token 的後台 fetch 端點回 503 feature_not_configured；頻道頁與 bot 端照常。"""

import logging
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from starlib import twitch_enforcement, twitch_speech_check, twitch_tokens
from starlib.database import APIType, TwitchBotJoinChannel
from starlib.exceptions import FeatureNotConfiguredError
from starServer.dashboard import channel_health, channels, twitch_control
from tests.helpers.dashboard_auth import FRONTEND, make_app, make_twitch_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

CHANNEL = 2130000123


@pytest.fixture
def unconfigured(monkeypatch):
    missing = Mock(side_effect=FeatureNotConfiguredError(APIType.Twitch, 3))
    for module in (twitch_tokens, twitch_speech_check):
        monkeypatch.setattr(module, "sqldb", Mock(get_oauth_client=missing))
    monkeypatch.setattr(twitch_speech_check, "_client_id", None)


@pytest.fixture
def host(monkeypatch, repo, unconfigured) -> TestClient:
    for module in (channels, channel_health, twitch_enforcement):
        monkeypatch.setattr(module, "sqldb", repo)
    monkeypatch.setattr(twitch_control, "channel_status", AsyncMock(return_value=twitch_control.BotOffline()))
    monkeypatch.setattr(twitch_control, "call_channel", AsyncMock(return_value={"result": "lifted"}))
    repo.add(TwitchBotJoinChannel(twitch_id=CHANNEL, state="enabled"))
    sid = make_twitch_session(repo, twitch_id=str(CHANNEL), login="host", name="Host")
    client = TestClient(
        make_app(), base_url=f"https://testserver/dashboard/channels/{CHANNEL}/", headers={"Origin": FRONTEND}
    )
    client.cookies.set("dashboard_session", sid)
    return client


def assert_not_configured(response):
    assert (response.status_code, response.json()) == (503, {"error": "feature_not_configured"})


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "stream-info", None),
        ("POST", "commands", {"name": "hi", "response": "哈囉"}),
    ],
)
def test_fetch_endpoints_answer_503(host, method, path, body):
    assert_not_configured(host.request(method, path, json=body))


def test_channel_page_still_loads_without_error_log(host, caplog):
    caplog.set_level(logging.ERROR)

    response = host.get(f"https://testserver/dashboard/channels/{CHANNEL}")

    assert response.status_code == 200, response.text
    assert "token_invalid" not in response.json()["health"]["issues"]
    assert not caplog.records
