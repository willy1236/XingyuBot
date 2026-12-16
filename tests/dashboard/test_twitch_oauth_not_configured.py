"""Twitch seq 3（實況主授權 client）缺少時：共用 token helper 不記 ERROR。"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from starlib import twitch_tokens
from starlib.database import APIType
from starlib.exceptions import FeatureNotConfiguredError
from starServer.twitch_bot import stream_info

NOT_CONFIGURED = FeatureNotConfiguredError(APIType.Twitch, 3)


def test_broadcaster_token_helper_reports_not_configured_without_error_log(monkeypatch, caplog):
    monkeypatch.setattr(twitch_tokens, "sqldb", Mock(get_oauth_client=Mock(side_effect=NOT_CONFIGURED)))
    caplog.set_level(logging.DEBUG)

    result = twitch_tokens.broadcaster_token_blocking(1)

    assert result == twitch_tokens.TokenInvalid("not_configured")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_chat_command_authorization_replies_failed_instead_of_raising(monkeypatch):
    monkeypatch.setattr(stream_info.commands, "may_manage", AsyncMock(return_value=True))
    monkeypatch.setattr(stream_info, "_db", AsyncMock(side_effect=NOT_CONFIGURED))
    cmd = SimpleNamespace(reply=AsyncMock())

    assert asyncio.run(stream_info._authorize(cmd, 1)) is None
    cmd.reply.assert_awaited_once_with(stream_info._FAILED)
