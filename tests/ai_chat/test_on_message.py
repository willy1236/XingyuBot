"""A-02：`bot_event.on_message` 接上 AI 管線後，介紹 embed、提及回報、貢丸防制的行為。"""

from __future__ import annotations

import asyncio

import pytest

from starDiscord.cmds import bot_event
from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message


def on_message(bot, message) -> None:
    cog = bot_event.event(bot)
    asyncio.run(cog.on_message(message))


def scene(bot, guild_id=None):
    guild = make_guild(bot, guild_id)
    return guild, make_channel(guild), make_member(guild)


class TestNotEnabledGuildUnchanged:
    def test_given_not_enabled_when_mention_with_text_then_no_reply(self, bot, model):
        guild, channel, member = scene(bot)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        msg.add_reaction.assert_not_awaited()
        assert model.calls == []


class TestMentionReport:
    @pytest.mark.parametrize("content_kind", ["mention"])
    def test_given_not_enabled_when_mention_then_reported(self, bot, model, content_kind):
        guild, channel, member = scene(bot)
        content = bot.user.mention if content_kind == "only_mention" else f"{bot.user.mention} 你好"
        msg = make_message(channel, member, content, mentions=[bot.user])

        on_message(bot, msg)

        bot.mentioned.assert_awaited_once_with(msg)
        assert model.calls == []
