"""A-02：`bot_event.on_message` 接上 AI 管線後，介紹 embed、提及回報、貢丸防制的行為。"""

from __future__ import annotations

import asyncio

import discord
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
    def test_given_not_enabled_when_only_mention_then_about_embed(self, bot, model):
        guild, channel, member = scene(bot)
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_awaited_once_with(embed=bot.about_embed.return_value)
        assert model.calls == []

    def test_given_not_enabled_when_mention_with_text_then_no_reply(self, bot, model):
        guild, channel, member = scene(bot)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        msg.add_reaction.assert_not_awaited()
        assert model.calls == []

    def test_given_not_enabled_when_reply_to_bot_then_no_reply(self, bot, model):
        guild, channel, member = scene(bot)
        ours = make_message(channel, bot.user, "我是星羽")
        msg = make_message(channel, member, "你好", reply_to=ours)

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        assert model.calls == []


class TestEnabledGuild:
    def test_given_enabled_when_only_mention_then_ai_reply_not_about_embed(self, bot, model, enable_ai):
        guild, channel, member = scene(bot)
        enable_ai(guild.id)
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_awaited_once()
        assert "embed" not in msg.reply.await_args.kwargs
        bot.about_embed.assert_not_called()
        assert len(model.calls) == 1

    def test_given_enabled_when_other_bot_mentions_then_no_reply(self, bot, model, enable_ai):
        guild, channel, _ = scene(bot)
        enable_ai(guild.id)
        other_bot = make_member(guild, name="別的 bot", bot=True)
        msg = make_message(channel, other_bot, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        msg.add_reaction.assert_not_awaited()
        assert model.calls == []

    def test_given_enabled_when_webhook_mentions_then_no_reply(self, bot, model, enable_ai):
        guild, channel, member = scene(bot)
        enable_ai(guild.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user], webhook_id=42)

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        assert model.calls == []

    @pytest.mark.parametrize("content_kind", ["only_mention", "mention"])
    def test_given_enabled_scheduled_channel_then_no_reply_no_reaction_no_about(
        self, bot, model, enable_ai, notify_channel_rows, content_kind
    ):
        from starlib.database import NotifyChannelType

        guild, channel, member = scene(bot)
        enable_ai(guild.id)
        notify_channel_rows(guild.id, NotifyChannelType.ApexRotation, channel.id)
        content = bot.user.mention if content_kind == "only_mention" else f"{bot.user.mention} 地圖呢"
        msg = make_message(channel, member, content, mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_not_awaited()
        msg.add_reaction.assert_not_awaited()
        channel.send.assert_not_awaited()
        bot.about_embed.assert_not_called()
        assert model.calls == []


class TestMentionReport:
    def test_given_enabled_when_ai_replies_then_mention_not_reported(self, bot, model, enable_ai):
        guild, channel, member = scene(bot)
        enable_ai(guild.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_awaited_once()
        bot.mentioned.assert_not_awaited()

    @pytest.mark.parametrize("content_kind", ["only_mention", "mention"])
    def test_given_not_enabled_when_mention_then_reported(self, bot, model, content_kind):
        guild, channel, member = scene(bot)
        content = bot.user.mention if content_kind == "only_mention" else f"{bot.user.mention} 你好"
        msg = make_message(channel, member, content, mentions=[bot.user])

        on_message(bot, msg)

        bot.mentioned.assert_awaited_once_with(msg)
        assert model.calls == []

    def test_given_ai_raises_then_mention_reported_without_about_embed(self, bot, model, enable_ai, monkeypatch):
        guild, channel, member = scene(bot)
        enable_ai(guild.id)

        async def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(bot_event, "handle_message", boom)
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        on_message(bot, msg)

        bot.mentioned.assert_awaited_once_with(msg)
        bot.about_embed.assert_not_called()

    def test_given_owner_when_mention_in_not_enabled_guild_then_not_reported(self, bot, model):
        guild, channel, member = scene(bot)
        bot.is_owner.return_value = True
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        bot.mentioned.assert_not_awaited()

    def test_given_non_owner_when_mention_in_dm_then_reported_and_forwarded(self, bot, model):
        guild, _, member = scene(bot)
        channel = make_channel(guild)
        channel.__class__ = discord.DMChannel
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        on_message(bot, msg)

        bot.mentioned.assert_awaited_once_with(msg)
        bot.dm.assert_awaited_once_with(msg)
        assert model.calls == []

    @pytest.mark.parametrize(
        ("owner", "author_is_bot", "reported"), [(False, False, True), (True, False, False), (False, True, False)]
    )
    def test_mention_everyone_report(self, bot, model, owner, author_is_bot, reported):
        guild, channel, _ = scene(bot)
        author = make_member(guild, bot=author_is_bot)
        bot.is_owner.return_value = owner
        msg = make_message(channel, author, "@everyone 集合")
        msg.mention_everyone = True

        on_message(bot, msg)

        assert bot.mention_everyone.await_count == int(reported)


class TestExistingBehaviourKept:
    def test_given_happycamp_enabled_when_mention_with_meatball_then_timeout_still_applied(
        self, bot, model, enable_ai, monkeypatch
    ):
        guild, channel, member = scene(bot)
        monkeypatch.setattr(bot_event, "happycamp_guild", [guild.id])
        enable_ai(guild.id)
        msg = make_message(channel, member, f"{bot.user.mention} 貢丸好吃嗎", mentions=[bot.user])

        on_message(bot, msg)

        member.timeout_for.assert_awaited_once()
        assert member.timeout_for.await_args.kwargs.get("reason") == "打出貢丸相關詞彙"
