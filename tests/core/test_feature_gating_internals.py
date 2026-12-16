"""T-02 驗收測試（tests/runtime）碰不到的內部分支。"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starDiscord.uiElement.base_view import BaseView
from starlib import runtime
from starlib.database import APIType
from starlib.database.postgresql.credential_map import CREDENTIAL_MAP, REQUIRED_FIELDS
from starlib.exceptions import FeatureNotConfiguredError


def test_credential_map_entries_are_unique_and_use_known_readers():
    keys = [(c.api_type, c.seq) for c in CREDENTIAL_MAP]
    assert len(keys) == len(set(keys))
    assert all(reader in REQUIRED_FIELDS for c in CREDENTIAL_MAP for reader in c.readers)


class _FakeDb:
    """所有讀取方法都成功，`absent` 內的 (api_type, seq) 拋未設定。"""

    def __init__(self, absent=()):
        self.absent = set(absent)

    def __getattr__(self, name):
        def read(api_type, seq):
            if (api_type, seq) in self.absent:
                raise FeatureNotConfiguredError(api_type, seq)

        return read


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_twitch_entry_lists_only_the_credential_tw_api_uses(caplog):
    absent = [(APIType.Twitch, 1), (APIType.Riot, 1)]
    configured = runtime._load_configured(runtime.Entry.TWITCH, _FakeDb(absent))

    [line] = _warnings(caplog)
    assert "Twitch API" in line
    assert "Riot" not in line
    assert (int(APIType.Riot), 1) not in configured, "不列進 warning，但 is_configured 仍反映實際結果"


def test_nothing_is_logged_when_every_credential_is_present_or_entry_is_script(caplog):
    runtime._load_configured(runtime.Entry.DISCORD, _FakeDb())
    runtime._load_configured(runtime.Entry.SCRIPT, _FakeDb([(APIType.Riot, 1)]))
    assert _warnings(caplog) == []


def test_credential_with_two_readers_is_missing_when_either_is_missing():
    class OneReaderFails(_FakeDb):
        def get_identifier_secret(self, api_type, seq):
            if api_type is APIType.Line:
                raise FeatureNotConfiguredError(api_type, seq)

    assert (int(APIType.Line), 1) not in runtime._load_configured(runtime.Entry.TEST, OneReaderFails())


def _interaction(done: bool):
    interaction = MagicMock()
    interaction.response.is_done = MagicMock(return_value=done)
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def test_base_view_uses_followup_when_the_interaction_already_responded():
    interaction = _interaction(done=True)
    view = object.__new__(BaseView)

    asyncio.run(view.on_error(FeatureNotConfiguredError(APIType.Riot), MagicMock(), interaction))

    interaction.followup.send.assert_awaited_once_with("此功能未設定", ephemeral=True)
    interaction.response.send_message.assert_not_called()


def test_base_view_leaves_other_errors_to_pycord(monkeypatch):
    handled = AsyncMock()
    monkeypatch.setattr(discord.ui.View, "on_error", handled)
    interaction = _interaction(done=False)
    error = ValueError("x")

    asyncio.run(object.__new__(BaseView).on_error(error, MagicMock(), interaction))

    handled.assert_awaited_once()
    interaction.response.send_message.assert_not_called()


def test_is_configured_rejects_a_credential_missing_from_the_map():
    with pytest.raises(ValueError):
        runtime.is_configured(APIType.Discord, 1)
