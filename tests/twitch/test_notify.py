"""Twitch 追隨通知：Discord 端的目的頻道解析與 handler。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from starDiscord.cmds import twitch_notify
from starDiscord.cmds.twitch_notify import NotConfigured, resolve_action_channel

TWITCH_ID = "900000000000000002"


@pytest.fixture
def join_config(monkeypatch):
    """替換 sqldb.get_twitch_join_channel；回傳可設定的 holder。"""
    holder = SimpleNamespace(value=None)
    monkeypatch.setattr(twitch_notify.sclient.sqldb, "get_twitch_join_channel", lambda twitch_id: holder.value)
    return holder


def test_resolve_not_configured_when_no_row(join_config):
    assert resolve_action_channel(MagicMock(), TWITCH_ID) == NotConfigured()
