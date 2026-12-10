"""`format_message` 的 mention 轉換：頻道與身分組要附 ID，設定類 tool 才填得出來。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message

CHANNEL_ID = 111111111111111111
ROLE_ID = 222222222222222222
UNKNOWN_ID = 333333333333333333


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


def test_channel_and_role_mentions_keep_name_and_raw_mention(send):
    text = send(f"發到 <#{CHANNEL_ID}> 並 tag <@&{ROLE_ID}>")

    assert text == f"發到 #公告 <#{CHANNEL_ID}> 並 tag @直播 <@&{ROLE_ID}>"


def test_unresolved_channel_and_role_mentions_stay_raw(send):
    content = f"<#{UNKNOWN_ID}> <@&{UNKNOWN_ID}>"

    assert send(content) == content


def test_member_mention_shows_display_name_only(send):
    member = make_member(send.guild, name="小華")

    assert send(f"<@{member.id}> <@!{member.id}> 嗨", mentions=[member]) == "@小華 @小華 嗨"


def test_everyone_and_here_are_still_neutralised(send):
    assert send("@everyone @here") == "@​everyone @​here"


def test_typed_channel_name_gets_no_id(send):
    assert send("發到 #公告") == "發到 #公告"
