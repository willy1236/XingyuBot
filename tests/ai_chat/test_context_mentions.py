"""`format_message` 的 mention 轉換：頻道與身分組要附 ID，設定類 tool 才填得出來。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message

CHANNEL_ID = 111111111111111111
ROLE_ID = 222222222222222222


@pytest.fixture
def send(bot):
    """`send(content, mentions=[...])` → 該訊息送給模型的內容（不含作者前綴）。"""
    guild = make_guild(bot)
    guild.get_channel_or_thread = {CHANNEL_ID: SimpleNamespace(name="公告")}.get
    guild.get_role = {ROLE_ID: SimpleNamespace(name="直播")}.get
    channel = make_channel(guild)
    author = make_member(guild, name="小明")

    def _send(content: str, mentions=()) -> str:
        from starDiscord.ai_chat.context import format_message

        msg = make_message(channel, author, content, mentions=mentions)
        return format_message(msg).removeprefix(f"[小明 ({author.id})] ")

    _send.guild = guild  # pyright: ignore[reportFunctionMemberAccess]
    return _send


def test_everyone_and_here_are_still_neutralised(send):
    assert send("@everyone @here") == "@​everyone @​here"
