"""twitch_bot.events 的事件回應：讀頻道設定、關閉、自訂文字與快取失效、追隨限流、讀取失敗的退路（真實 PostgreSQL，測完 rollback）。"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from starlib import twitch_audit, twitch_event_responses
from starlib.messaging import cache_invalidation
from starlib.twitch_audit import AuditActor
from starServer.twitch_bot import events, speech, state

TWITCH_ID = 2000000081
ACTOR = AuditActor("twitch", "1", "streamer")


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def _env(monkeypatch, repo):
    for module in (events, twitch_event_responses, twitch_audit):
        monkeypatch.setattr(module, "sqldb", repo)
    monkeypatch.setattr(cache_invalidation, "invalidate", lambda *a, **k: None)
    monkeypatch.setattr(events, "_responses", {})
    monkeypatch.setattr(events, "_follow_last", {})
    monkeypatch.setattr(events, "_version", 0)
    monkeypatch.setattr(events, "get_bus", lambda: MagicMock())
    monkeypatch.setattr(speech, "_live", {})
    monkeypatch.setattr(state, "chat", MagicMock(send_message=AsyncMock()), raising=False)
    clock = Clock()
    monkeypatch.setattr(events, "_now", clock)
    return clock


@pytest.fixture
def clock(_env):
    return _env


def sent() -> list[str]:
    return [call.args[1] for call in state.chat.send_message.await_args_list]


def save(kind, enabled=True, template="自訂 {user}"):
    twitch_event_responses.save(TWITCH_ID, ACTOR, "dashboard", kind, enabled, template)


def follow_event(name="小明"):
    return SimpleNamespace(
        metadata=SimpleNamespace(message_timestamp=datetime.now(UTC)),
        event=SimpleNamespace(
            broadcaster_user_id=str(TWITCH_ID),
            broadcaster_user_login="host",
            broadcaster_user_name="主播",
            user_name=name,
            user_login=name,
        ),
    )


def enable(kind):
    """開啟事件並使用預設文字（沒有設定時預設是關閉）。"""
    save(kind, template=twitch_event_responses.DEFAULTS[kind])


def test_沒有設定時預設關閉_不發言_bus_事件照發(monkeypatch):
    bus = MagicMock()
    monkeypatch.setattr(events, "get_bus", lambda: bus)
    run(events.on_follow(follow_event()))
    assert sent() == []
    assert bus.publish.call_count == 1


def test_追隨回應每個頻道_10_秒內只回一則_不排隊(clock):
    enable("follow")
    run(events.on_follow(follow_event("甲")))
    clock.now += 9.9
    run(events.on_follow(follow_event("乙")))
    assert sent() == ["感謝 甲 的追隨！"]
    clock.now += 0.1
    run(events.on_follow(follow_event("丙")))
    assert sent() == ["感謝 甲 的追隨！", "感謝 丙 的追隨！"]


def test_讀取設定失敗時視為關閉_不發言_bus_事件照發(monkeypatch):
    def broken(twitch_id):
        raise RuntimeError("db down")

    bus = MagicMock()
    monkeypatch.setattr(events, "_load", broken)
    monkeypatch.setattr(events, "get_bus", lambda: bus)
    run(events.on_follow(follow_event()))
    assert sent() == []
    assert bus.publish.call_count == 1
