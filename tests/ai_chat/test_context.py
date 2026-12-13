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


def test_each_message_written_as_display_name_user_id_content(bot):
    guild, channel, member = setup(bot)
    msg = make_message(channel, member, "你好")

    text = build(msg)

    assert f"[小明 ({member.id})] 你好" in text


def test_reply_chain_followed_via_fetch_when_not_resolved(bot):
    guild, channel, member = setup(bot)
    first = make_message(channel, member, "鏈一")
    second = make_message(channel, bot.user, "鏈二", reply_to=first, resolved=False)
    trigger = make_message(channel, member, "鏈三", reply_to=second)
    channel.history = lambda *a, **kw: _empty()  # 只靠回覆鏈

    text = build(trigger)

    for content in ("鏈一", "鏈二", "鏈三"):
        assert content in text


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


def test_history_and_chain_deduplicated_and_sorted_by_time(bot):
    guild, channel, member = setup(bot)
    other = make_member(guild, name="小華")
    a = make_message(channel, member, "訊息A")
    make_message(channel, other, "訊息B")
    c = make_message(channel, bot.user, "訊息C", reply_to=a)
    trigger = make_message(channel, member, "訊息D", reply_to=c)

    text = build(trigger)

    from starDiscord.ai_chat.context import CONVERSATION_HEADING

    assert "訊息B" in text.split(CONVERSATION_HEADING)[0], text
    conversation = text.split(CONVERSATION_HEADING)[1]
    positions = [conversation.find(s) for s in ("訊息A", "訊息C", "訊息D")]
    assert all(p >= 0 for p in positions), text
    assert positions == sorted(positions), text
    for s in ("訊息A", "訊息C"):
        assert text.count(s) == 1, f"{s} 同時在回覆鏈與頻道歷史裡，只能出現一次：\n{text}"


def test_history_limited_to_20_messages_before_trigger(bot):
    guild, channel, member = setup(bot)
    for i in range(30):
        make_message(channel, member, f"歷史#{i:02d}#")
    trigger = make_message(channel, member, "觸發")
    make_message(channel, member, "之後的訊息")

    text = build(trigger)

    assert "歷史#29#" in text and "歷史#10#" in text
    assert "歷史#09#" not in text
    assert "之後的訊息" not in text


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


def test_reply_chain_from_others_counts_as_conversation(bot):
    from starDiscord.ai_chat.context import CONVERSATION_HEADING

    guild, channel, member = setup(bot)
    other = make_member(guild, name="小華")
    replied = make_message(channel, other, "有人知道這是什麼嗎")
    trigger = make_message(channel, member, "星羽你知道嗎", reply_to=replied)

    text = build(trigger)

    assert "有人知道這是什麼嗎" in text.split(CONVERSATION_HEADING)[1], text


def test_no_channel_section_when_only_conversation(bot):
    from starDiscord.ai_chat.context import CHANNEL_HEADING

    guild, channel, member = setup(bot)
    make_message(channel, member, "嗨")
    trigger = make_message(channel, member, "在嗎")

    assert CHANNEL_HEADING not in build(trigger)
