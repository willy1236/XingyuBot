"""Twitch seq 3（實況主授權 client）缺少時：後台 callback 交給共用 503 handler，共用 token helper 不記 ERROR。"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

from starlib import twitch_tokens
from starlib.database import APIType
from starlib.exceptions import FeatureNotConfiguredError
from starServer.dashboard import channel_activation as enable
from starServer.dashboard import twitch_login as login
from starServer.twitch_bot import stream_info

NOT_CONFIGURED = FeatureNotConfiguredError(APIType.Twitch, 3)


@pytest.fixture
def request_and_cookie():
    request = Request({"type": "http", "query_string": b"code=fixture", "headers": []})
    cookie = SimpleNamespace(origin="https://example.test", next="/dashboard", channel_id="1")
    return request, cookie


@pytest.fixture
def reported(monkeypatch):
    sent = Mock()
    monkeypatch.setattr(login, "capture_exception_safe", sent)
    monkeypatch.setattr(enable, "capture_exception_safe", sent)
    return sent


def test_login_callback_lets_the_error_reach_the_503_handler(monkeypatch, request_and_cookie, reported):
    monkeypatch.setattr(login, "new_twitch_oauth", AsyncMock(side_effect=NOT_CONFIGURED))
    with pytest.raises(FeatureNotConfiguredError):
        asyncio.run(login._handle_login(*request_and_cookie))
    reported.assert_not_called()


def test_enable_callback_lets_the_error_reach_the_503_handler(monkeypatch, request_and_cookie, reported):
    monkeypatch.setattr(enable, "new_twitch_oauth", AsyncMock(side_effect=NOT_CONFIGURED))
    monkeypatch.setattr(enable, "lookup_followed_session", AsyncMock(return_value=object()))
    monkeypatch.setattr(enable, "_owner_redirect", AsyncMock(return_value=None))
    monkeypatch.setattr(enable, "run_db", AsyncMock(return_value=False))
    with pytest.raises(FeatureNotConfiguredError):
        asyncio.run(enable._handle_enable(*request_and_cookie))
    reported.assert_not_called()


def test_broadcaster_token_helper_reports_unavailable_without_error_log(monkeypatch, caplog):
    monkeypatch.setattr(twitch_tokens, "sqldb", Mock(get_oauth_client=Mock(side_effect=NOT_CONFIGURED)))
    caplog.set_level(logging.DEBUG)

    result = twitch_tokens.broadcaster_token_blocking(1)

    assert result == twitch_tokens.TokenInvalid("unavailable")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_chat_command_authorization_replies_failed_instead_of_raising(monkeypatch):
    monkeypatch.setattr(stream_info.commands, "may_manage", AsyncMock(return_value=True))
    monkeypatch.setattr(stream_info, "_db", AsyncMock(side_effect=NOT_CONFIGURED))
    cmd = SimpleNamespace(reply=AsyncMock())

    assert asyncio.run(stream_info._authorize(cmd, 1)) is None
    cmd.reply.assert_awaited_once_with(stream_info._FAILED)
