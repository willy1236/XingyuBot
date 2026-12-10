"""A-03：頻道開關與封鎖——`starlib.ai_chat.access` 的讀寫與記憶體即時生效，以及管線在頻道關閉、成員被封鎖時的行為。

`access` 的讀取只看記憶體；寫入與 `load()` 走模組的 `sqldb`。儲存層測試把它換成 `repo`（外層交易，測完 rollback），
結束時用真的測試資料庫重新 `load()`，讓記憶體回到與 DB 一致；管線測試沿用 A-02 的作法走真的測試資料庫並自行還原。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    make_channel,
    make_guild,
    make_member,
    make_message,
    make_thread,
    next_guild_id,
    next_id,
    patch_seam,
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


def _field(item, name: str):
    return item[name] if isinstance(item, dict) else getattr(item, name)


class _NoDB:
    def __getattr__(self, name):
        raise AssertionError(f"讀取函式不應碰 DB（存取了 sqldb.{name}）")


# ── 儲存層 ────────────────────────────────────────────────


class TestChannelSwitch:
    def test_unknown_channel_is_enabled(self, access_db):
        from starlib.ai_chat import access

        assert access.channel_enabled(next_id()) is True

    def test_disable_then_enable_takes_effect_immediately(self, access_db):
        from starlib.ai_chat import access

        guild_id, channel_id, other = next_guild_id(), next_id(), next_id()

        access.set_channel_enabled(guild_id, channel_id, False)
        assert access.channel_enabled(channel_id) is False
        assert access.channel_enabled(other) is True

        access.set_channel_enabled(guild_id, channel_id, True)
        assert access.channel_enabled(channel_id) is True

    def test_disabled_channel_survives_reload(self, access_db):
        from starlib.ai_chat import access

        guild_id, channel_id = next_guild_id(), next_id()
        access.set_channel_enabled(guild_id, channel_id, False)

        access.load()

        assert access.channel_enabled(channel_id) is False

    def test_reenabled_channel_stays_enabled_after_reload(self, access_db):
        from starlib.ai_chat import access

        guild_id, channel_id = next_guild_id(), next_id()
        access.set_channel_enabled(guild_id, channel_id, False)
        access.set_channel_enabled(guild_id, channel_id, True)

        access.load()

        assert access.channel_enabled(channel_id) is True

    def test_load_reads_ai_channel_disabled_table(self, access_db):
        from starlib.ai_chat import access

        guild_id, channel_id = next_guild_id(), next_id()
        access_db.session.execute(
            text(
                "INSERT INTO ai_chat.ai_channel_disabled (channel_id, guild_id, disabled_at) "
                "VALUES (:channel_id, :guild_id, :at)"
            ),
            {"channel_id": channel_id, "guild_id": guild_id, "at": nowtz()},
        )
        access_db.session.flush()

        access.load()

        assert access.channel_enabled(channel_id) is False

    def test_channel_enabled_reads_memory_only(self, access_db, monkeypatch):
        from starlib.ai_chat import access

        guild_id, channel_id = next_guild_id(), next_id()
        access.set_channel_enabled(guild_id, channel_id, False)
        monkeypatch.setattr(access, "sqldb", _NoDB())

        assert access.channel_enabled(channel_id) is False
        assert access.channel_enabled(next_id()) is True


class TestBlock:
    def test_unknown_user_is_not_blocked(self, access_db):
        from starlib.ai_chat import access

        assert access.user_blocked(next_id()) is False

    def test_block_and_unblock_take_effect_immediately(self, access_db):
        from starlib.ai_chat import access

        user_id = next_id()

        access.set_blocked(user_id, True, note="洗版")
        assert access.user_blocked(user_id) is True

        access.set_blocked(user_id, False)
        assert access.user_blocked(user_id) is False

    def test_list_blocked_shows_blocked_users_with_note(self, access_db):
        from starlib.ai_chat import access

        kept, released = next_id(), next_id()
        access.set_blocked(kept, True, note="洗版")
        access.set_blocked(released, True)
        access.set_blocked(released, False)

        entries = {_field(e, "user_id"): e for e in access.list_blocked()}

        assert kept in entries
        assert released not in entries
        assert _field(entries[kept], "note") == "洗版"
        assert _field(entries[kept], "blocked_at") is not None

    def test_block_without_note(self, access_db):
        from starlib.ai_chat import access

        user_id = next_id()
        access.set_blocked(user_id, True)

        entries = {_field(e, "user_id"): e for e in access.list_blocked()}
        assert _field(entries[user_id], "note") is None

    def test_blocked_user_survives_reload(self, access_db):
        from starlib.ai_chat import access

        user_id = next_id()
        access.set_blocked(user_id, True)

        access.load()

        assert access.user_blocked(user_id) is True

    def test_load_reads_ai_blocked_user_table(self, access_db):
        from starlib.ai_chat import access

        user_id = next_id()
        access_db.session.execute(
            text("INSERT INTO ai_chat.ai_blocked_user (user_id, blocked_at, note) VALUES (:user_id, :at, NULL)"),
            {"user_id": user_id, "at": nowtz()},
        )
        access_db.session.flush()

        access.load()

        assert access.user_blocked(user_id) is True

    def test_user_blocked_reads_memory_only(self, access_db, monkeypatch):
        from starlib.ai_chat import access

        user_id = next_id()
        access.set_blocked(user_id, True)
        monkeypatch.setattr(access, "sqldb", _NoDB())

        assert access.user_blocked(user_id) is True
        assert access.user_blocked(next_id()) is False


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


class TestDisabledChannel:
    def test_mention_in_disabled_channel_is_not_ai(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_silent(msg, channel, model)

    def test_reply_to_bot_in_disabled_channel_is_not_ai(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        ours = make_message(channel, bot.user, "我是星羽")
        msg = make_message(channel, member, "你好", reply_to=ours)

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_silent(msg, channel, model)

    def test_only_mention_in_disabled_channel_gets_about_embed(self, bot, scene, model, disable_channel):
        guild, channel, member = scene
        disable_channel(guild.id, channel.id)
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        on_message(bot, msg)

        msg.reply.assert_awaited_once_with(embed=bot.about_embed.return_value)
        assert model.calls == []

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

    def test_reenabled_channel_replies_again(self, bot, scene, model):
        from starlib.ai_chat import access

        guild, channel, member = scene
        access.set_channel_enabled(guild.id, channel.id, False)
        access.set_channel_enabled(guild.id, channel.id, True)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED
        msg.reply.assert_awaited_once()


class TestBlockedUser:
    def test_blocked_user_mention_gets_no_reaction_at_all(self, bot, scene, model, block_user):
        guild, channel, member = scene
        block_user(member.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT
        assert_silent(msg, channel, model)

    def test_blocked_user_only_mention_gets_no_about_embed(self, bot, scene, model, block_user):
        guild, channel, member = scene
        block_user(member.id)
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        on_message(bot, msg)

        bot.about_embed.assert_not_called()
        assert_silent(msg, channel, model)

    def test_blocked_user_reply_to_bot_is_silent(self, bot, scene, model, block_user):
        guild, channel, member = scene
        block_user(member.id)
        ours = make_message(channel, bot.user, "我是星羽")
        msg = make_message(channel, member, "你好", reply_to=ours)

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

    def test_blocked_user_gets_no_hourglass_even_when_limited(self, bot, scene, model, block_user, monkeypatch):
        from starlib.ai_chat import quota

        patch_seam(monkeypatch, quota, "check", lambda guild_id, user_id: "limited")
        guild, channel, member = scene
        block_user(member.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT
        assert_silent(msg, channel, model)

    def test_unblocked_user_gets_reply_again(self, bot, scene, model):
        from starlib.ai_chat import access

        guild, channel, member = scene
        access.set_blocked(member.id, True)
        access.set_blocked(member.id, False)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED
        msg.reply.assert_awaited_once()
