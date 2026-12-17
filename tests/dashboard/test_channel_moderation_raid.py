"""C-05：以 Raid 事件、聊天室及後台 API 驗收暫停過濾。"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from starServer.twitch_bot import events
from tests.dashboard.test_channel_moderation import (
    BOT,
    LINK,
    channel_id,  # noqa: F401 (fixture)
    host,  # noqa: F401 (fixture)
    start_chat,  # noqa: F401 (fixture)
)
from tests.dashboard.test_channel_moderation_filters import enable  # noqa: F401 (fixture)

EMOTE_SPAM = "😀🎉😀🎉"


@pytest.fixture
def raid(monkeypatch, repo, channel_id):
    bus = Mock()
    monkeypatch.setattr(events, "sqldb", repo)
    monkeypatch.setattr(events, "get_bus", lambda: bus)
    payload = SimpleNamespace(
        metadata=SimpleNamespace(message_timestamp=datetime(2026, 11, 24, tzinfo=UTC)),
        event=SimpleNamespace(
            from_broadcaster_user_name="Raider",
            to_broadcaster_user_id=channel_id,
            to_broadcaster_user_login="host",
            to_broadcaster_user_name="Host",
            viewers=42,
        ),
    )

    def receive():
        asyncio.run(events.on_channel_raid(payload))

    return receive


@pytest.mark.parametrize(
    ("kind", "message", "count"),
    [
        ("emote", EMOTE_SPAM, 1),
    ],
)
def test_預設暫停兩分鐘且連結照常處罰(enable, start_chat, raid, channel_id, kind, message, count):
    enable(kind)
    enable("link")
    chat = start_chat()
    raid()

    chat.now += 119
    for _ in range(count):
        chat.send(message)
    link = chat.send(LINK)
    assert chat.deletions == [(channel_id, BOT, link.id)]
    assert chat.timeouts == []

    # 跨訊息重複的三則訊息使用另一位觀眾，以免和暫停時的訊息共用記錄。
    chat.now += 2
    for _ in range(count - 1):
        chat.send(message, uid="2000000970", login="bob")
    violation = chat.send(message, uid="2000000970", login="bob")
    assert chat.deletions == [(channel_id, BOT, link.id), (channel_id, BOT, violation.id)]
    assert chat.timeouts == []
