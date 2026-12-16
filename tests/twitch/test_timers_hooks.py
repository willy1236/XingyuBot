"""events.py、commands.py 呼叫 timers 的時機：W-06 只改 timers.py，呼叫點在這裡固定下來。"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from starServer.twitch_bot import events, state

TWITCH_ID = 900000000000000001


def run(coro):
    return asyncio.run(coro)


async def agen(*items):
    for item in items:
        yield item


def stream_event():
    return SimpleNamespace(
        metadata=SimpleNamespace(message_timestamp=datetime.now(UTC)),
        event=SimpleNamespace(
            broadcaster_user_id=str(TWITCH_ID),
            broadcaster_user_login="host",
            broadcaster_user_name="主播",
            started_at=datetime.now(UTC),
        ),
    )


@pytest.fixture
def calls(monkeypatch):
    recorded: list[tuple] = []
    for name in ("on_stream_online", "on_stream_offline", "on_chat_message"):

        async def hook(*args, _name=name):
            recorded.append((_name, *args))

        monkeypatch.setattr(events.timers, name, hook)
    monkeypatch.setattr(events, "get_bus", lambda: MagicMock())
    monkeypatch.setattr(state, "join_channels", {})
    monkeypatch.setattr(state, "chat", MagicMock(username="Star_Bot", send_message=AsyncMock()), raising=False)
    return recorded


def test_online_calls_timers_even_if_helix_cannot_find_the_stream(calls, monkeypatch):
    """stream.online 事件本身就確認開台；Helix 延遲查不到直播時，計時訊息照常開始，只是不發開台回應與通知。"""
    monkeypatch.setattr(state, "twitch", MagicMock(get_streams=lambda user_id: agen()), raising=False)
    monkeypatch.setattr(events.asyncio, "sleep", AsyncMock())
    run(events.on_stream_online(stream_event()))
    assert calls == [("on_stream_online", TWITCH_ID)]
    state.chat.send_message.assert_not_awaited()
