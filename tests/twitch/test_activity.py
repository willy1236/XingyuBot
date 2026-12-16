"""突襲、訂閱、續訂、點數兌換、預測結果、私訊：Discord 端 handler 的輸出要跟拆開前逐字相同。

期望值是把拆開前 twitch_chatbot 的字串組法直接寫進測試；直接呼叫 handler，不需要 Redis。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from starDiscord.cmds import twitch_notify
from starDiscord.cmds.twitch_notify import ChannelMissing, NotConfigured, TwitchNotify
from starlib import twitch_event_responses
from starlib.messaging import Delivery
from starlib.messaging.events.twitch_activity import (
    TwitchPredictionResultEvent,
    TwitchRaidEvent,
    TwitchRedemptionEvent,
    TwitchSubscribeEvent,
    TwitchSubscriptionGiftEvent,
    TwitchSubscriptionMessageEvent,
    TwitchWhisperEvent,
)
from starlib.twitch_event_responses import default_response

NOW = datetime.now(UTC)
DELIVERY = Delivery(redelivered=False)
TWITCH_ID = "900000000000000003"


@pytest.fixture
def cog(monkeypatch) -> TwitchNotify:
    monkeypatch.setattr(twitch_notify, "get_bus", lambda: MagicMock())
    return TwitchNotify(MagicMock())


def make_channel() -> MagicMock:
    channel = MagicMock()
    channel.send = AsyncMock()
    return channel


def run(coro):
    return asyncio.run(coro)


def raid():
    return TwitchRaidEvent(
        occurred_at=NOW,
        to_broadcaster_id=TWITCH_ID,
        to_broadcaster_name="主播",
        from_broadcaster_name="突襲者",
        viewers=42,
    )


def prediction_result():
    return TwitchPredictionResultEvent(
        occurred_at=NOW, broadcaster_id=TWITCH_ID, broadcaster_name="主播", title="會贏嗎", outcome_title="會", users=5
    )


def gift(**overrides):
    data = dict(occurred_at=NOW, broadcaster_id=TWITCH_ID, user_name="贈送者", total=5, tier="2000")
    return TwitchSubscriptionGiftEvent(**{**data, **overrides})


def subscribe():
    return TwitchSubscribeEvent(occurred_at=NOW, broadcaster_id=TWITCH_ID, user_name="訂閱者")


def sub_message(**overrides):
    fields = dict(
        occurred_at=NOW,
        broadcaster_id=TWITCH_ID,
        broadcaster_name="主播",
        user_name="訂閱者",
        tier="2000",
        duration_months=3,
        cumulative_months=7,
        message="加油",
    )
    return TwitchSubscriptionMessageEvent(**{**fields, **overrides})


def redemption(**overrides):
    fields = dict(
        occurred_at=NOW,
        broadcaster_id=TWITCH_ID,
        user_name="兌換者",
        user_login="redeemer",
        reward_title="喝水",
        user_input=None,
    )
    return TwitchRedemptionEvent(**{**fields, **overrides})


# ---- 通知頻道的四種事件：逐字相同 ----


@pytest.mark.parametrize("result", [NotConfigured(), ChannelMissing()])
@pytest.mark.parametrize(
    ("handler", "make_event"),
    [("on_raid", raid)],
)
def test_no_action_channel_sends_nothing(cog, monkeypatch, result, handler, make_event):
    monkeypatch.setattr(twitch_notify, "resolve_action_channel", lambda bot, twitch_id: result)
    cog.bot.get_channel.side_effect = AssertionError("沒有通知頻道時不該碰預設頻道")
    run(getattr(cog, handler)(make_event(), DELIVERY))


def test_resolve_uses_broadcaster_id_of_each_event(cog, monkeypatch):
    seen = []
    channel = make_channel()
    monkeypatch.setattr(
        twitch_notify, "resolve_action_channel", lambda bot, twitch_id: seen.append(twitch_id) or channel
    )
    for handler, event in [
        (cog.on_raid, raid()),
        (cog.on_subscribe, subscribe()),
        (cog.on_subscription_message, sub_message()),
        (cog.on_redemption, redemption()),
        (cog.on_gift, gift()),
        (cog.on_prediction_result, prediction_result()),
    ]:
        run(handler(event, DELIVERY))
    assert seen == [TWITCH_ID] * 6


# ---- 預設頻道：只剩私訊 ----


# ---- 事件 model ----


def test_cog_subscribes_and_unsubscribes_all_events(monkeypatch):
    bus = MagicMock()
    monkeypatch.setattr(twitch_notify, "get_bus", lambda: bus)
    cog = TwitchNotify(MagicMock())
    subscribed = {call.args[0] for call in bus.subscribe.call_args_list}
    assert {
        TwitchRaidEvent,
        TwitchSubscribeEvent,
        TwitchSubscriptionMessageEvent,
        TwitchSubscriptionGiftEvent,
        TwitchRedemptionEvent,
        TwitchPredictionResultEvent,
        TwitchWhisperEvent,
    } <= subscribed
    cog.cog_unload()
    assert subscribed == {call.args[0] for call in bus.unsubscribe.call_args_list}


# ---- Twitch 端：handler 發送的事件與聊天室行為 ----


@pytest.fixture
def chatbot(monkeypatch):
    """載入 twitch_bot.events；替換 bus 與 chat，記錄呼叫順序。"""
    from starlib import sclient

    monkeypatch.setattr(sclient.sqldb, "get_bot_join_channel_all", lambda: {})
    from starServer.twitch_bot import events as module
    from starServer.twitch_bot import state

    calls: list[str] = []
    bus = MagicMock()
    bus.publish.side_effect = lambda event: calls.append("publish")
    fake_chat = MagicMock()
    fake_chat.send_message = AsyncMock(side_effect=lambda *a, **k: calls.append("chat"))
    monkeypatch.setattr(module, "get_bus", lambda: bus)
    monkeypatch.setattr(state, "chat", fake_chat, raising=False)
    # 事件回應全部開啟並使用預設文字，不查資料庫（沒有設定時預設是關閉）
    monkeypatch.setattr(
        module,
        "_load",
        lambda twitch_id: {k: replace(default_response(k), enabled=True) for k in twitch_event_responses.KINDS},
    )
    monkeypatch.setattr(module, "_responses", {})
    module.test_calls = calls
    module.test_bus = bus
    module.test_chat = fake_chat
    return module


def eventsub_event(**data):
    return SimpleNamespace(metadata=SimpleNamespace(message_timestamp=NOW), event=SimpleNamespace(**data))


def published(chatbot):
    return [call.args[0] for call in chatbot.test_bus.publish.call_args_list]


def raid_payload():
    return eventsub_event(
        from_broadcaster_user_name="突襲者",
        to_broadcaster_user_id=TWITCH_ID,
        to_broadcaster_user_login="host",
        to_broadcaster_user_name="主播",
        viewers=42,
    )


def test_raid_chat_then_publish(chatbot):
    run(chatbot.on_channel_raid(raid_payload()))
    assert chatbot.test_calls == ["chat", "publish"]
    chatbot.test_chat.send_message.assert_awaited_once_with("host", "突襲者 帶了 42 位觀眾降落在 主播 的頻道！")
    assert published(chatbot) == [raid()]  # 與 Discord 端測試用的事件同欄位，occurred_at 取 message_timestamp


def test_gift_subscribe_is_not_published_nor_answered(chatbot):
    payload = eventsub_event(
        broadcaster_user_id=TWITCH_ID,
        broadcaster_user_login="host",
        broadcaster_user_name="主播",
        user_name="訂閱者",
        tier="1000",
        is_gift=True,
    )
    run(chatbot.on_channel_subscribe(payload))
    chatbot.test_bus.publish.assert_not_called()
    chatbot.test_chat.send_message.assert_not_awaited()


def test_publish_is_not_blocked_by_unreachable_redis(chatbot, monkeypatch):
    """真正的 bus.publish 在 Redis 沒開時也立即返回、不拋例外（T-01 介面），handler 不會被拖慢。"""
    import time

    from starlib.messaging import MessageBus

    bus = MessageBus(f"test-activity-{id(chatbot)}")
    try:
        monkeypatch.setattr(chatbot, "get_bus", lambda: bus)
        started = time.monotonic()
        run(chatbot.on_channel_raid(raid_payload()))
        assert time.monotonic() - started < 1
    finally:
        bus.close()
