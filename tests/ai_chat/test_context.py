"""A-02：`starDiscord.ai_chat.context.build` 組出的對話文字。"""

from __future__ import annotations

import asyncio

from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message


def build(message) -> str:
    from starDiscord.ai_chat.context import build

    return asyncio.run(build(message))


def setup(bot):
    guild = make_guild(bot)
    channel = make_channel(guild)
    return guild, channel, make_member(guild, name="小明")


def test_reply_chain_capped_at_50_levels(bot):
    guild, channel, member = setup(bot)
    msgs = [make_message(channel, member, "鏈#000#")]
    for i in range(1, 61):
        msgs.append(make_message(channel, member, f"鏈#{i:03d}#", reply_to=msgs[-1], resolved=False))
    channel.history = lambda *a, **kw: _empty()

    text = build(msgs[-1])

    assert "鏈#060#" in text
    assert "鏈#059#" in text
    assert "鏈#005#" not in text, "回覆鏈最多往上 50 層"
    assert channel.fetch_message.await_count <= 50


def test_reply_chain_stops_at_deleted_message(bot):
    guild, channel, member = setup(bot)
    root = make_message(channel, member, "根訊息")
    deleted = make_message(channel, member, "已刪除", reply_to=root)
    middle = make_message(channel, member, "中間", reply_to=deleted, resolved=False)
    trigger = make_message(channel, member, "觸發", reply_to=middle)
    channel._deleted.add(deleted.id)
    channel.history = lambda *a, **kw: _empty()

    text = build(trigger)

    assert "中間" in text and "觸發" in text
    assert "已刪除" not in text
    assert "根訊息" not in text


class _empty:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def flatten(self):
        return []


def test_speaker_and_own_replies_in_conversation_others_in_channel_section(bot):
    from starDiscord.ai_chat.context import CHANNEL_HEADING, CONVERSATION_HEADING

    guild, channel, member = setup(bot)
    other = make_member(guild, name="小華")
    asked = make_message(channel, member, "推薦一款遊戲")
    make_message(channel, guild.me, "可以試試看星露谷", reply_to=asked)
    chat = make_message(channel, other, "今天好熱")
    make_message(channel, guild.me, "記得喝水", reply_to=chat)
    trigger = make_message(channel, member, "那這個要多少錢")

    text = build(trigger)

    channel_part, conversation_part = text.split(CONVERSATION_HEADING)
    assert CHANNEL_HEADING in channel_part
    for s in ("今天好熱", "記得喝水"):
        assert s in channel_part, text
    for s in ("推薦一款遊戲", "可以試試看星露谷", "【觸發訊息】"):
        assert s in conversation_part, text
