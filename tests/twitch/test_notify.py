"""Twitch 追隨通知：Discord 端的目的頻道解析與 handler，以及追隨事件經 Redis 的來回。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from starDiscord.cmds import twitch_notify
from starDiscord.cmds.twitch_notify import NotConfigured, resolve_action_channel
from starlib.messaging import Delivery, MessageBus
from starlib.messaging.events.twitch_follow import TwitchFollowEvent

TWITCH_ID = "900000000000000002"


def make_event(**overrides) -> TwitchFollowEvent:
    fields = dict(
        occurred_at=datetime.now(UTC),
        broadcaster_id=TWITCH_ID,
        broadcaster_name="主播",
        follower_name="追隨者",
        follower_login="follower_login",
    )
    return TwitchFollowEvent(**{**fields, **overrides})


@pytest.fixture
def join_config(monkeypatch):
    """替換 sqldb.get_twitch_join_channel；回傳可設定的 holder。"""
    holder = SimpleNamespace(value=None)
    monkeypatch.setattr(twitch_notify.sclient.sqldb, "get_twitch_join_channel", lambda twitch_id: holder.value)
    return holder


def test_resolve_not_configured_when_no_row(join_config):
    assert resolve_action_channel(MagicMock(), TWITCH_ID) == NotConfigured()


@pytest.mark.integration
def test_follow_event_travels_between_two_buses():
    """Twitch 端（發送）→ Redis → Discord 端（消費）：欄位原樣到達，handler 在指定的 loop 上執行。"""
    prefix = f"test-twitch-notify-{uuid4().hex}"
    sender = MessageBus(prefix)
    receiver = MessageBus(prefix)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    received: list[tuple[TwitchFollowEvent, Delivery, asyncio.AbstractEventLoop]] = []
    done = threading.Event()

    async def handler(event: TwitchFollowEvent, delivery: Delivery) -> None:
        received.append((event, delivery, asyncio.get_running_loop()))
        done.set()

    try:
        receiver.subscribe(TwitchFollowEvent, handler, loop)
        receiver.start("discord")
        event = make_event()
        sender.publish(event)
        assert done.wait(10)
        got, delivery, handler_loop = received[0]
        assert got == event
        assert delivery.redelivered is False
        assert handler_loop is loop
    finally:
        sender.close()
        receiver.close()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
