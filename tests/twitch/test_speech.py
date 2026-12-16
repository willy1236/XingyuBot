"""twitch_bot.speech：變數代入、發言前的 AutoMod 檢查與擋下紀錄。"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from starServer.twitch_bot import events, speech, state
from starServer.twitch_bot.speech import SpeechContext, StreamInfo

TWITCH_ID = 2000000041
NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


def ctx(**kw) -> SpeechContext:
    return SpeechContext(twitch_id=TWITCH_ID, channel="頻道名", now=NOW, **kw)


@pytest.fixture(autouse=True)
def _reset(monkeypatch, repo):
    # 擋下紀錄寫進綁在外層交易的 repo，測完 rollback
    monkeypatch.setattr(speech, "sqldb", repo)
    monkeypatch.setattr(speech, "_live", {})
    monkeypatch.setattr(speech, "_channel_info", {})
    monkeypatch.setattr(speech, "_check_cache", {})
    monkeypatch.setattr(state, "chat", MagicMock(send_message=AsyncMock()), raising=False)
    monkeypatch.setattr(state, "twitch", MagicMock(), raising=False)


# ── render ──


def test_模板代入變數():
    text = speech.render("感謝 {user}，已經 {count} 次，來自 {channel}", ctx(user="小明", count=3))
    assert text == "感謝 小明，已經 3 次，來自 頻道名"


def test_觀眾輸入的大括號不會被再展開():
    assert speech.render("{args}", ctx(user="小明", args="{user}")) == "{user}"


# ── prepare ──


# ── say ──


@pytest.fixture
def check(monkeypatch):
    mock = AsyncMock(return_value="ok")
    monkeypatch.setattr(speech, "check_text", mock)
    return mock


def say(template, context, **kw):
    kw.setdefault("source_kind", "command")
    kw.setdefault("source_key", "hi")
    return run(speech.say("host", TWITCH_ID, template, context, **kw))


def test_含_args_被擋下時不送出並寫擋下紀錄(check):
    check.return_value = "blocked"
    assert say("你說 {args}", ctx(user="a", args="壞話"), source_key="hello") is False
    state.chat.send_message.assert_not_awaited()
    [row] = speech.sqldb.list_twitch_automod_blocks(TWITCH_ID)
    assert (row.source_kind, row.source_key, row.text, row.reason) == ("command", "hello", "你說 壞話", "automod")


def test_含_touser_檢查失敗時不送出並標原因(check):
    check.return_value = "unavailable"
    assert say("hi {touser}", ctx(user="a")) is False
    state.chat.send_message.assert_not_awaited()
    [row] = speech.sqldb.list_twitch_automod_blocks(TWITCH_ID)
    assert row.reason == "check_failed"


# ── events 維護開台資訊 ──


def test_開台與下播事件維護開台資訊(monkeypatch):
    monkeypatch.setattr(events, "get_bus", lambda: MagicMock())
    monkeypatch.setattr(events.timers, "on_stream_online", AsyncMock())
    monkeypatch.setattr(events.timers, "on_stream_offline", AsyncMock())
    monkeypatch.setattr(state, "join_channels", {})
    started = NOW - timedelta(minutes=1)

    async def streams(user_id):
        yield SimpleNamespace(
            id="1",
            user_login="host",
            game_id="1",
            game_name="g",
            type="live",
            title="t",
            viewer_count=1,
            started_at=started,
            language="zh",
            thumbnail_url="x",
            tag_ids=[],
            tags=[],
            is_mature=False,
        )

    async def users(user_ids):
        yield SimpleNamespace(profile_image_url="p")

    state.twitch.get_streams = streams
    state.twitch.get_users = users
    event = SimpleNamespace(
        metadata=SimpleNamespace(message_timestamp=NOW),
        event=SimpleNamespace(
            broadcaster_user_id=str(TWITCH_ID),
            broadcaster_user_login="host",
            broadcaster_user_name="主播",
            started_at=started,
        ),
    )
    run(events.on_stream_online(event))
    assert speech.current_stream(TWITCH_ID) == StreamInfo(started, "g", "t")
    run(events.on_stream_offline(event))
    assert speech.current_stream(TWITCH_ID) is None
    assert speech._live == {TWITCH_ID: None}
