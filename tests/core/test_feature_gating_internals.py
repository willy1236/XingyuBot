"""T-02 驗收測試（tests/runtime）碰不到的內部分支。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord

from starDiscord.uiElement.base_view import BaseView
from starlib import runtime
from starlib.database import APIType
from starlib.exceptions import FeatureNotConfiguredError


class _FakeDb:
    """所有讀取方法都成功，`absent` 內的 (api_type, seq) 拋未設定。"""

    def __init__(self, absent=()):
        self.absent = set(absent)

    def __getattr__(self, name):
        def read(api_type, seq):
            if (api_type, seq) in self.absent:
                raise FeatureNotConfiguredError(api_type, seq)

        return read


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
