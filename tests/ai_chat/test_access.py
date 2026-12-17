"""A-03：頻道開關與封鎖——`starlib.ai_chat.access` 的讀寫與記憶體即時生效，以及管線在頻道關閉、成員被封鎖時的行為。

`access` 的讀取只看記憶體；寫入與 `load()` 走模組的 `sqldb`。儲存層測試把它換成 `repo`（外層交易，測完 rollback），
結束時用真的測試資料庫重新 `load()`，讓記憶體回到與 DB 一致；管線測試沿用 A-02 的作法走真的測試資料庫並自行還原。
"""

from __future__ import annotations

import asyncio

import pytest

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from tests.ai_chat.fakes import (
    make_channel,
    make_guild,
    make_member,
    make_message,
    make_thread,
    next_guild_id,
    next_id,
    sent_calls,
)


@pytest.fixture
def access_db(repo, monkeypatch):
    from starlib.ai_chat import access

    monkeypatch.setattr(access, "sqldb", repo)
    yield repo
    monkeypatch.undo()
    access.load()
    real_sqldb.release_session()


# ── 儲存層 ────────────────────────────────────────────────


class TestChannelSwitch:
    def test_disabled_channel_survives_reload(self, access_db):
        from starlib.ai_chat import access

        guild_id, channel_id = next_guild_id(), next_id()
        access.set_channel_enabled(guild_id, channel_id, False)

        access.load()

        assert access.channel_enabled(channel_id) is False


class TestBlock:
    def test_blocked_user_survives_reload(self, access_db):
        from starlib.ai_chat import access

        user_id = next_id()
        access.set_blocked(user_id, True)

        access.load()

        assert access.user_blocked(user_id) is True


# ── 管線 ──────────────────────────────────────────────────


def handle(bot, message) -> bool:
    from starDiscord.ai_chat.pipeline import handle_message

    return asyncio.run(handle_message(bot, message))


def on_message(bot, message) -> None:
    from starDiscord.cmds import bot_event

    asyncio.run(bot_event.event(bot).on_message(message))


@pytest.fixture
def scene(bot, enable_ai):
    guild = make_guild(bot)
    enable_ai(guild.id)
    return guild, make_channel(guild), make_member(guild)


def assert_silent(message, channel, model):
    assert sent_calls(message.reply, channel.send) == []
    message.add_reaction.assert_not_awaited()
    assert model.calls == []


class TestGuildNotEnabled:
    def test_mention_in_guild_without_ai_is_not_ai(self, bot, model):
        guild = make_guild(bot)
        channel = make_channel(guild)
        msg = make_message(channel, make_member(guild), f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_silent(msg, channel, model)


class TestDisabledChannel:
    def test_mention_in_disabled_channel_is_not_ai(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_silent(msg, channel, model)

    def test_thread_under_disabled_channel_is_not_ai(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        thread = make_thread(channel)
        msg = make_message(thread, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_silent(msg, thread, model)

    def test_other_channel_in_same_guild_still_replies(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        other = make_channel(guild, name="other")
        msg = make_message(other, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED
        msg.reply.assert_awaited_once()


class TestBlockedUser:
    def test_blocked_user_mention_gets_no_reaction_at_all(self, bot, scene, model, block_user):
        guild, channel, member = scene
        block_user(member.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT
        assert_silent(msg, channel, model)

    def test_blocked_user_is_silent_in_every_enabled_guild(self, bot, model, enable_ai, block_user):
        user_id = next_id()
        block_user(user_id)
        for _ in range(2):
            guild = make_guild(bot)
            enable_ai(guild.id)
            channel = make_channel(guild)
            member = make_member(guild, user_id=user_id)
            msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

            assert handle(bot, msg) is Handling.SILENT
            assert_silent(msg, channel, model)
