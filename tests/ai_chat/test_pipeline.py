"""A-02：`starDiscord.ai_chat.pipeline.handle_message` 的觸發判斷、回覆與失敗處理。

模型以 FunctionModel 替換（`model` fixture），Discord 物件見 `fakes.py`。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import discord
import pytest
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior

from starDiscord.ai_chat.pipeline import Handling
from starlib.database import NotifyChannelType
from tests.ai_chat.fakes import (
    call_text,
    make_channel,
    make_guild,
    make_member,
    make_message,
    make_thread,
    none_mentions_dict,
    patch_seam,
    patch_seam_anywhere,
    sent_calls,
)


def handle(bot, message) -> bool:
    from starDiscord.ai_chat.pipeline import handle_message

    return asyncio.run(handle_message(bot, message))


@pytest.fixture
def scene(bot, enable_ai):
    """開放 AI 的伺服器、一個一般頻道、一位成員。"""
    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    member = make_member(guild)
    return guild, channel, member


def assert_no_response(message, channel, model):
    assert message.reply.await_count == 0, message.reply.await_args_list
    assert channel.send.await_count == 0, channel.send.await_args_list
    assert message.add_reaction.await_count == 0, message.add_reaction.await_args_list
    assert model.calls == []


def assert_replied_without_ping(message, channel):
    calls = sent_calls(message.reply, channel.send)
    assert len(calls) == 1, calls
    assert message.reply.await_count == 1, "回覆要用 message.reply 回在觸發訊息上"
    call = message.reply.await_args
    assert call.kwargs.get("mention_author") is False
    allowed = call.kwargs.get("allowed_mentions")
    assert isinstance(allowed, discord.AllowedMentions), allowed
    assert allowed.to_dict() == none_mentions_dict()
    return call_text(call)


# ── 觸發與回覆 ────────────────────────────────────────────


class TestMentionReply:
    def test_given_enabled_guild_when_mention_bot_hello_then_reply_in_channel_without_ping(self, bot, scene, model):
        guild, channel, member = scene
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED

        text = assert_replied_without_ping(msg, channel)
        assert text == model.reply
        assert len(model.calls) == 1
        assert "你好" in model.seen_text()

    def test_given_model_text_with_mentions_when_reply_then_allowed_mentions_none(self, bot, scene, model):
        guild, channel, member = scene
        model.reply = f"<@{member.id}> @everyone 看這裡"
        msg = make_message(channel, member, f"{bot.user.mention} 叫大家", mentions=[bot.user])

        handle(bot, msg)

        assert_replied_without_ping(msg, channel)

    def test_given_only_mention_when_handled_then_conversation_reply_not_about_embed(self, bot, scene, model):
        guild, channel, member = scene
        msg = make_message(channel, member, bot.user.mention, mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED

        text = assert_replied_without_ping(msg, channel)
        assert text == model.reply
        assert "embed" not in msg.reply.await_args.kwargs
        bot.about_embed.assert_not_called()

    def test_given_long_model_text_when_reply_then_truncated_to_2000_with_ellipsis(self, bot, scene, model):
        guild, channel, member = scene
        model.reply = "星" * 2500
        msg = make_message(channel, member, f"{bot.user.mention} 說很多", mentions=[bot.user])

        handle(bot, msg)

        text = assert_replied_without_ping(msg, channel)
        assert len(text) <= 2000
        assert text.endswith("…")

    def test_given_thread_under_enabled_guild_when_mention_then_reply(self, bot, scene, model):
        guild, channel, member = scene
        thread = make_thread(channel)
        msg = make_message(thread, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED

        assert_replied_without_ping(msg, thread)


class TestReplyChain:
    @pytest.mark.parametrize("ping", [True, False], ids=["ping", "no-ping"])
    def test_given_reply_to_bot_when_handled_then_reply_with_whole_chain_as_context(self, bot, scene, model, ping):
        guild, channel, member = scene
        other = make_member(guild, name="小華")
        first = make_message(channel, member, "第一句：今天想吃拉麵", mentions=[bot.user])
        bot_reply = make_message(channel, bot.user, "第二句：拉麵不錯", reply_to=first)
        make_message(channel, other, "路人訊息：天氣好熱")
        # bot 的回覆在快取裡只帶 message_id，要靠 fetch_message 往上找
        bot_reply.reference.resolved = None
        bot_reply.reference.cached_message = None
        trigger = make_message(
            channel, member, "第三句：哪家好吃", reply_to=bot_reply, mentions=[bot.user] if ping else []
        )

        assert handle(bot, trigger) is Handling.RESPONDED

        assert_replied_without_ping(trigger, channel)
        seen = model.seen_text()
        for text in ("第一句：今天想吃拉麵", "第二句：拉麵不錯", "第三句：哪家好吃"):
            assert text in seen, f"{text!r} 不在送給模型的內容裡：\n{seen}"

    def test_given_reply_to_bot_stream_notification_when_handled_then_reply(self, bot, scene, model):
        guild, channel, member = scene
        embed = discord.Embed(title="某實況主開台了", description="一起來看")
        notification = make_message(channel, bot.user, "@通知 開台囉", embeds=[embed])
        trigger = make_message(channel, member, "這是誰啊", reply_to=notification)

        assert handle(bot, trigger) is Handling.RESPONDED

        assert_replied_without_ping(trigger, channel)

    def test_given_reply_to_other_member_without_mention_then_not_ai(self, bot, scene, model):
        guild, channel, member = scene
        other = make_member(guild, name="小華")
        theirs = make_message(channel, other, "我是小華")
        trigger = make_message(channel, member, "嗨小華", reply_to=theirs)

        assert handle(bot, trigger) is Handling.NOT_MINE
        assert_no_response(trigger, channel, model)


# ── 不回應的情況 ──────────────────────────────────────────


class TestNotTriggered:
    def test_given_message_without_mention_or_reply_then_false(self, bot, scene, model):
        guild, channel, member = scene
        msg = make_message(channel, member, "大家好")

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_no_response(msg, channel, model)

    def test_given_other_bot_mentions_bot_then_false_and_silent(self, bot, scene, model):
        guild, channel, _ = scene
        other_bot = make_member(guild, name="別的 bot", bot=True)
        msg = make_message(channel, other_bot, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_no_response(msg, channel, model)

    def test_given_webhook_mentions_bot_then_false_and_silent(self, bot, scene, model):
        guild, channel, member = scene
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user], webhook_id=123)

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_no_response(msg, channel, model)

    def test_given_other_bot_replies_to_bot_then_false(self, bot, scene, model):
        guild, channel, member = scene
        other_bot = make_member(guild, name="別的 bot", bot=True)
        ours = make_message(channel, bot.user, "我是星羽")
        msg = make_message(channel, other_bot, "收到", reply_to=ours)

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_no_response(msg, channel, model)

    @pytest.mark.parametrize("kind", ["mention", "only_mention", "reply"])
    def test_given_guild_not_enabled_then_false(self, bot, model, kind):
        guild = make_guild(bot)
        channel = make_channel(guild)
        member = make_member(guild)
        if kind == "reply":
            ours = make_message(channel, bot.user, "我是星羽")
            msg = make_message(channel, member, "你好", reply_to=ours)
        else:
            content = bot.user.mention if kind == "only_mention" else f"{bot.user.mention} 你好"
            msg = make_message(channel, member, content, mentions=[bot.user])

        assert handle(bot, msg) is Handling.NOT_MINE
        assert_no_response(msg, channel, model)


class TestScheduledChannel:
    @pytest.mark.parametrize("notify_type", [NotifyChannelType.WeatherForecast, NotifyChannelType.ApexRotation])
    @pytest.mark.parametrize("kind", ["mention", "only_mention", "reply"])
    def test_given_scheduled_notify_channel_then_handled_but_silent(
        self, bot, scene, model, notify_channel_rows, notify_type, kind
    ):
        guild, _, member = scene
        channel = make_channel(guild, name="weather")
        notify_channel_rows(guild.id, notify_type, channel.id)
        if kind == "reply":
            ours = make_message(channel, bot.user, "今日天氣")
            msg = make_message(channel, member, "明天呢", reply_to=ours, mentions=[bot.user])
        else:
            content = bot.user.mention if kind == "only_mention" else f"{bot.user.mention} 你好"
            msg = make_message(channel, member, content, mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT, "定時通知頻道的觸發歸 AI（不出介紹 embed），但不回應"
        assert_no_response(msg, channel, model)

    def test_given_thread_under_scheduled_channel_then_silent(self, bot, scene, model, notify_channel_rows):
        guild, _, member = scene
        channel = make_channel(guild, name="weather")
        notify_channel_rows(guild.id, NotifyChannelType.WeatherForecast, channel.id)
        thread = make_thread(channel)
        msg = make_message(thread, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT
        assert_no_response(msg, thread, model)

    def test_given_non_scheduled_notify_channel_then_reply(self, bot, scene, model, notify_channel_rows):
        guild, _, member = scene
        channel = make_channel(guild, name="announcements")
        notify_channel_rows(guild.id, NotifyChannelType.AllAnnouncements, channel.id)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED
        assert_replied_without_ping(msg, channel)


class TestCannotSend:
    def test_given_bot_cannot_send_messages_then_handled_and_silent(self, bot, scene, model):
        guild, _, member = scene
        channel = make_channel(guild, name="readonly", send_messages=False)
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.SILENT
        assert_no_response(msg, channel, model)


# ── 模型失敗 ──────────────────────────────────────────────


@pytest.fixture
def blocked_reports(monkeypatch):
    from starDiscord.ai_chat import safety

    spy = AsyncMock()
    patch_seam(monkeypatch, safety, "report_blocked", spy)
    return spy


@pytest.fixture
def exchanges(monkeypatch):
    from starlib.ai_chat import log

    recorded = []
    patch_seam(monkeypatch, log, "record_exchange", recorded.append)
    return recorded


def force_classification(monkeypatch, result: str) -> None:
    """safety 例外的實際型別待實測（卡上「風險」），這裡直接把分類結果固定下來。"""
    import starDiscord.ai_chat.pipeline  # noqa: F401  確保使用端已載入

    patch_seam_anywhere(
        monkeypatch,
        "classify_failure",
        lambda exc: result,
        ["starDiscord.ai_chat.pipeline", "starDiscord.ai_chat.safety", "starlib.ai_chat.model"],
    )


class TestModelFailure:
    @pytest.mark.parametrize(
        "error",
        [
            ModelHTTPError(500, "gemini", {"error": {"message": "internal"}}),
            ModelHTTPError(429, "gemini", {"error": {"status": "RESOURCE_EXHAUSTED"}}),
        ],
        ids=["api_error", "quota_exhausted"],
    )
    def test_given_model_api_error_then_x_reaction_no_reply_no_retry(
        self, bot, scene, model, blocked_reports, exchanges, error
    ):
        guild, channel, member = scene
        model.error = error
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED

        msg.add_reaction.assert_awaited_once_with("❌")
        assert sent_calls(msg.reply, channel.send) == []
        assert len(model.calls) == 1, "模型失敗不重試"
        blocked_reports.assert_not_awaited()
        assert [e.outcome for e in exchanges] == ["error"]

    def test_given_safety_block_then_x_reaction_report_blocked_no_reply_no_retry(
        self, bot, scene, model, blocked_reports, exchanges, monkeypatch
    ):
        from starDiscord.ai_chat.safety import BlockedEvent

        guild, channel, member = scene
        model.error = UnexpectedModelBehavior("blocked by safety")
        force_classification(monkeypatch, "safety")
        msg = make_message(channel, member, f"{bot.user.mention} 危險的話", mentions=[bot.user])

        assert handle(bot, msg) is Handling.RESPONDED

        msg.add_reaction.assert_awaited_once_with("❌")
        assert sent_calls(msg.reply, channel.send) == []
        assert len(model.calls) == 1, "safety 擋下不重試"
        blocked_reports.assert_awaited_once()
        called_bot, event = blocked_reports.await_args.args
        assert called_bot is bot
        assert isinstance(event, BlockedEvent)
        assert (event.guild_id, event.channel_id, event.user_id, event.trigger_message_id) == (
            guild.id,
            channel.id,
            member.id,
            msg.id,
        )
        assert "危險的話" in event.context
        assert [e.outcome for e in exchanges] == ["safety_blocked"]


# ── 紀錄與告知的接縫 ──────────────────────────────────────


class TestSeams:
    def test_given_reply_then_record_exchange_replied(self, bot, scene, model, exchanges):
        guild, channel, member = scene
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        handle(bot, msg)

        assert len(exchanges) == 1
        ex = exchanges[0]
        assert ex.outcome == "replied"
        assert ex.kind == "reply"
        assert (ex.guild_id, ex.channel_id, ex.trigger_message_id, ex.trigger_author_id) == (
            guild.id,
            channel.id,
            msg.id,
            member.id,
        )
        assert ex.trigger_content == msg.content
        assert ex.reply_content == model.reply

    def test_given_thread_then_exchange_records_thread_id(self, bot, scene, model, exchanges):
        guild, channel, member = scene
        thread = make_thread(channel)
        msg = make_message(thread, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        handle(bot, msg)

        assert [e.channel_id for e in exchanges] == [thread.id]

    def test_given_notices_then_appended_as_small_text_within_2000(self, bot, scene, model, monkeypatch):
        from starlib.ai_chat import notices

        asked = []

        def take_notices(user_id, candidates):
            asked.append((user_id, set(candidates)))
            return ["對話紀錄會保存 30 天"]

        patch_seam(monkeypatch, notices, "take_notices", take_notices)
        guild, channel, member = scene
        model.reply = "星" * 2500
        msg = make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user])

        handle(bot, msg)

        text = assert_replied_without_ping(msg, channel)
        assert asked == [(member.id, {"log_retention", "analysis_retention"})]
        assert text.endswith("-# 對話紀錄會保存 30 天")
        assert len(text) <= 2000
        assert "…" in text
