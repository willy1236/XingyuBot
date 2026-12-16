"""Twitch seq 3 缺少時：用到實況主 token 的後台 fetch 端點回 503 feature_not_configured；頻道頁與 bot 端照常。"""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from starlib import twitch_enforcement, twitch_speech_check, twitch_tokens
from starlib.database import APIType, TwitchBotJoinChannel, TwitchEnforcementLog
from starlib.exceptions import FeatureNotConfiguredError
from starServer.dashboard import channel_health, channels, twitch_control
from starServer.twitch_bot import channels as bot_channels
from starServer.twitch_bot import stream_info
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
        ("GET", "stream-info/categories?q=game", None),
        ("PUT", "stream-info", {"title": "新標題"}),
        ("POST", "regulars", {"login": "viewer"}),
        ("POST", "commands", {"name": "hi", "response": "哈囉"}),
        ("POST", "timers", {"name": "t", "message": "哈囉", "interval_minutes": 10, "min_chat_lines": 0}),
    ],
)
def test_fetch_endpoints_answer_503(host, method, path, body):
    assert_not_configured(host.request(method, path, json=body))


def test_lift_punishment_answers_503_without_asking_the_bot(host, repo):
    row = TwitchEnforcementLog(
        twitch_id=CHANNEL,
        user_id=5,
        strike=1,
        message="bad link",
        user_login="viewer",
        user_name="Viewer",
        action="ban",
        filter="link",
        status="ok",
        at=datetime.now(UTC),
    )
    repo.add(row)

    assert_not_configured(host.post(f"enforcement/{row.id}/lift"))
    twitch_control.call_channel.assert_not_awaited()


def test_channel_page_still_loads_without_error_log(host, caplog):
    caplog.set_level(logging.ERROR)

    response = host.get(f"https://testserver/dashboard/channels/{CHANNEL}")

    assert response.status_code == 200, response.text
    assert "token_invalid" not in response.json()["health"]["issues"]
    assert not caplog.records


def test_helper_distinguishes_not_configured_without_log(unconfigured, caplog):
    caplog.set_level(logging.WARNING)

    assert twitch_tokens.broadcaster_token_blocking(1) == twitch_tokens.TokenInvalid("not_configured")
    assert not caplog.records


def test_bot_keeps_mod_state_unknown(monkeypatch):
    not_configured = AsyncMock(return_value=twitch_tokens.TokenInvalid("not_configured"))
    monkeypatch.setattr(twitch_tokens, "broadcaster_token", not_configured)

    assert asyncio.run(bot_channels.bot_is_mod(1)) is None


def test_bot_chat_command_replies_failed_not_reauthorize(monkeypatch):
    monkeypatch.setattr(stream_info.commands, "may_manage", AsyncMock(return_value=True))
    monkeypatch.setattr(stream_info, "_db", AsyncMock(return_value=True))
    not_configured = AsyncMock(return_value=twitch_tokens.TokenInvalid("not_configured"))
    monkeypatch.setattr(twitch_tokens, "broadcaster_token", not_configured)
    cmd = SimpleNamespace(reply=AsyncMock())

    assert asyncio.run(stream_info._authorize(cmd, 1)) is None
    cmd.reply.assert_awaited_once_with(stream_info._FAILED)
