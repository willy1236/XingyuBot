"""twitch_bot.timers：計時訊息的間隔、開台與下播、最少聊天量、設定重讀與 Chat 重啟（時間用假時鐘，發言與 Helix 用 mock）。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from starlib.database import TwitchTimer
from starServer.twitch_bot import channels, speech, timers

TWITCH_ID = 2000000091
OTHER_ID = 2000000092
LOGIN = "host"


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def config(timer_id=1, message="追隨喔", interval=10, lines=0, enabled=True):
    return timers.TimerConfig(timer_id, message, interval, lines, enabled)


@pytest.fixture(autouse=True)
def _env(monkeypatch, repo):
    monkeypatch.setattr(timers, "sqldb", repo)
    monkeypatch.setattr(timers, "_configs", {})
    monkeypatch.setattr(timers, "_runtime", {})
    monkeypatch.setattr(timers, "_online", {})
    clock = Clock()
    monkeypatch.setattr(timers, "_now", clock)
    monkeypatch.setattr(channels, "rooms", {TWITCH_ID: LOGIN})
    monkeypatch.setattr(speech, "say", AsyncMock(return_value=True))
    monkeypatch.setattr(speech, "prepare", AsyncMock())
    return clock


@pytest.fixture
def clock(_env):
    return _env


def setup_channel(*configs, online=True, twitch_id=TWITCH_ID):
    """直接放入設定；online 為真時用 on_stream_online 開台（從目前時間起算）。"""
    timers._apply(twitch_id, list(configs))
    if online:
        run(timers.on_stream_online(twitch_id))


# ── 間隔與開台 ──


def test_開台後第一則等滿一個間隔才發(clock):
    setup_channel(config(interval=10))
    clock.now += 599
    run(timers.tick())
    speech.say.assert_not_awaited()
    clock.now += 1
    run(timers.tick())
    assert speech.say.await_count == 1


def test_發送後重新計時_每個間隔發一次(clock):
    setup_channel(config(interval=5))
    for expected in (1, 2, 3):
        clock.now += 300
        run(timers.tick())
        run(timers.tick())  # 同一時間再檢查不會重複發
        assert speech.say.await_count == expected


def test_發送失敗或被擋下也重新計時(clock):
    speech.say.return_value = False
    setup_channel(config(interval=5))
    clock.now += 300
    run(timers.tick())
    clock.now += 30
    run(timers.tick())
    assert speech.say.await_count == 1


def test_沒開台不發_下播後停止_再開台重新計時(clock):
    setup_channel(config(interval=5), online=False)
    timers._online[TWITCH_ID] = False
    clock.now += 3000
    run(timers.tick())
    speech.say.assert_not_awaited()

    run(timers.on_stream_online(TWITCH_ID))
    clock.now += 300
    run(timers.tick())
    assert speech.say.await_count == 1

    run(timers.on_stream_offline(TWITCH_ID))
    clock.now += 3000
    run(timers.tick())
    assert speech.say.await_count == 1

    run(timers.on_stream_online(TWITCH_ID))
    clock.now += 299
    run(timers.tick())
    assert speech.say.await_count == 1  # 從再次開台起算
    clock.now += 1
    run(timers.tick())
    assert speech.say.await_count == 2


def test_一個頻道出錯不影響其他頻道(clock, monkeypatch):
    monkeypatch.setattr(channels, "rooms", {TWITCH_ID: LOGIN, OTHER_ID: "other"})
    setup_channel(config(1, "壞的"), twitch_id=TWITCH_ID)
    setup_channel(config(2, "好的"), twitch_id=OTHER_ID)
    speech.say.side_effect = [RuntimeError("boom"), True]
    clock.now += 600
    run(timers.tick())
    assert [c.args[2] for c in speech.say.await_args_list] == ["壞的", "好的"]


# ── 最少聊天量 ──


def test_最少聊天量_時間到但不足不發_第_10_則立刻發_bot_不計入(clock):
    setup_channel(config(interval=5, lines=10))
    clock.now += 300

    async def chat():
        for _ in range(9):
            await timers.on_chat_message(TWITCH_ID, False)
            await timers.on_chat_message(TWITCH_ID, True)  # bot 自己的訊息不計入
        await timers.tick()
        await asyncio.sleep(0)
        assert speech.say.await_count == 0
        await timers.on_chat_message(TWITCH_ID, False)
        await asyncio.sleep(0)
        assert speech.say.await_count == 1

    run(chat())
    assert timers._runtime[(TWITCH_ID, 1)].lines == 0


# ── 關閉、刪除與設定重讀 ──


def add(repo, twitch_id=TWITCH_ID, **kwargs):
    kwargs.setdefault("message", "m")
    kwargs.setdefault("interval_minutes", 5)
    return repo.save_twitch_timer(TwitchTimer(twitch_id=twitch_id, **kwargs))


def test_失效通知後重讀_關閉的立刻停止_新增的從現在起算(clock, repo):
    first = add(repo, message="a")
    run(timers.on_stream_online(TWITCH_ID))
    run(timers._on_invalidated(str(TWITCH_ID)))
    clock.now += 200
    second = add(repo, message="b")
    run(timers._on_invalidated(str(TWITCH_ID)))
    clock.now += 100  # first 滿 300 秒，second 才過 100 秒
    run(timers.tick())
    assert [c.args[2] for c in speech.say.await_args_list] == ["a"]

    first.enabled = False
    repo.save_twitch_timer(first)
    run(timers._on_invalidated(str(TWITCH_ID)))
    assert (TWITCH_ID, first.id) not in timers._runtime
    clock.now += 200
    run(timers.tick())
    assert [c.args[2] for c in speech.say.await_args_list] == ["a", "b"]
    assert second.id is not None


# ── bot 重啟時開台狀態未知 ──


def _prepare_returns(stream):
    async def prepare(template, ctx):
        ctx.stream = stream
        return ctx

    speech.prepare.side_effect = prepare


def test_查到沒開台就不發_也不重複查(clock):
    _prepare_returns(None)
    timers._apply(TWITCH_ID, [config(interval=5)])
    for _ in range(3):
        clock.now += 300
        run(timers.tick())
    speech.say.assert_not_awaited()
    assert speech.prepare.await_count == 1


# ── 啟動、重啟與收尾 ──


@pytest.fixture
def scheduler(monkeypatch):
    """換掉排程與失效註冊：記下每次排程在哪個 loop、被取消沒有。"""
    monkeypatch.setattr(timers, "_ticker", None)
    monkeypatch.setattr(timers, "_ticker_loop", None)
    scheduled: list[tuple[object, MagicMock]] = []

    def fake_run(coro, loop):
        coro.close()
        future = MagicMock()
        scheduled.append((loop, future))
        return future

    monkeypatch.setattr(timers.asyncio, "run_coroutine_threadsafe", fake_run)
    registered: list[tuple[str, object]] = []
    monkeypatch.setattr(
        timers.cache_invalidation, "on_invalidate", lambda cache, handler, loop: registered.append((cache, loop))
    )
    return scheduled, registered


def test_Chat_重啟換_loop_時改綁並重起排程_同一個_loop_不重複(scheduler):
    scheduled, registered = scheduler
    old, new = object(), object()
    timers._bind(old)
    timers._bind(old)
    assert len(scheduled) == 1
    timers._bind(new)
    assert [s[0] for s in scheduled] == [old, new]
    scheduled[0][1].cancel.assert_called_once()
    assert [r[1] for r in registered] == [old, old, new]
