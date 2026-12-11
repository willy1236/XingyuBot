"""設定寫入服務與提案 tool 測試共用：可增刪頻道的假伺服器、`tx_db` fixture、提案按鈕的操作。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib import sqldb
from tests.ai_chat.fakes import call_rendered_text, make_interaction, next_id
from tests.helpers.dashboard_notifies import fake_guild

SPEAKER_ID = 900000000000000001


@pytest.fixture
def tx_db(repo, monkeypatch):
    """讓全域 `sqldb` 改用 `repo` 的外層交易：服務與 tool 不論從哪個模組 import `sqldb`，寫入都隨測試 rollback。"""
    monkeypatch.setattr(sqldb, "_session_factory", repo.session)
    return repo


def settings_guild() -> SimpleNamespace:
    """`fake_guild()` 加上 mention、成員查詢與可在測試中刪除的頻道（`guild.deleted.add(channel_id)`）。"""
    guild = fake_guild()
    base_channel, base_role = guild.get_channel, guild.get_role
    guild.deleted = set()

    def get_channel(cid):
        channel = None if cid in guild.deleted else base_channel(cid)
        if channel is not None:
            channel.mention = f"<#{channel.id}>"
        return channel

    def get_role(rid):
        role = base_role(rid)
        if role is not None:
            role.mention = f"<@&{role.id}>"
        return role

    speaker = SimpleNamespace(
        id=SPEAKER_ID,
        display_name="管理員",
        guild_permissions=discord.Permissions(manage_channels=True),
    )
    guild.get_channel = guild.get_channel_or_thread = guild.get_thread = get_channel
    guild.get_role = get_role
    guild.get_member = lambda uid: speaker if uid == SPEAKER_ID else None
    guild.name = "測試伺服器"
    guild.speaker = speaker
    return guild


def tool_ctx(guild) -> SimpleNamespace:
    from starDiscord.ai_chat.deps import ChatDeps

    deps = ChatDeps(
        bot=MagicMock(),
        guild=guild,
        channel=MagicMock(),
        speaker=guild.speaker,
        trigger=MagicMock(),
    )
    return SimpleNamespace(deps=deps)


def mentions_channel(text: str, channel_id: int, name: str) -> bool:
    return f"<#{channel_id}>" in text or f"#{name}" in text


def mentions_role(text: str, role_id: int, name: str) -> bool:
    return f"<@&{role_id}>" in text or f"@{name}" in text


async def confirm_proposal(guild, items) -> str:
    """以 `ProposalView` 按下「確認」，回傳寫回提案訊息的文字。"""
    from starDiscord.ai_chat.proposal import ProposalView

    view = ProposalView(
        bot=MagicMock(is_owner=AsyncMock(return_value=False)), user_id=guild.speaker.id, guild=guild, items=list(items)
    )
    message = MagicMock(spec=discord.Message)
    message.id = next_id()
    message.edit = AsyncMock()
    view.message = message
    interaction = make_interaction(guild.speaker, message)
    [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
    await button.callback(interaction)
    return call_rendered_text(message.edit.await_args)
