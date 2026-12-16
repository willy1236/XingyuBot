"""T-05：Twitch bot 的結束碼、放棄重連、信號與清理。"""

import asyncio
import importlib
import signal
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import starServer.twitch_chatbot as chatbot


def make_thread(monkeypatch, *, connected=False, reachable=True) -> chatbot.TwitchBotThread:
    monkeypatch.setattr(chatbot.TwitchBotThread, "_CHAT_CHECK_INTERVAL", 0.01)
    monkeypatch.setattr(chatbot.TwitchBotThread, "_CHAT_DEAD_CHECKS", 2)
    monkeypatch.setattr(chatbot.TwitchBotThread, "_CHAT_START_TIMEOUT", 0.2)
    monkeypatch.setattr(chatbot, "_can_reach", lambda host, port: reachable)
    thread = chatbot.TwitchBotThread()
    thread.chat = MagicMock()
    thread.chat.is_connected.return_value = connected
    return thread


@pytest.fixture
def sentry(monkeypatch):
    exc_mock, msg_mock = MagicMock(), MagicMock()
    monkeypatch.setattr(chatbot, "capture_exception_safe", exc_mock)
    monkeypatch.setattr(chatbot, "capture_message_safe", msg_mock)
    return exc_mock, msg_mock


# ---- twitch_main ----


class FakeThread:
    """可控的 TwitchBotThread 替身。"""

    def __init__(self, *, ready=True, run_for=0.0, abnormal=False, die_on_stop=True, hang_cleanup=False):
        self.ready = threading.Event()
        self._ready_on_start = ready
        self.abnormal = abnormal
        self.stopped = threading.Event()
        self._run_for = run_for
        self._die_on_stop = die_on_stop
        self._hang_cleanup = hang_cleanup
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.cleanup_calls = 0

    def _run(self):
        if self._ready_on_start:
            self.ready.set()
        if self._die_on_stop:
            self.stopped.wait(self._run_for or 30)
        else:
            time.sleep(self._run_for)
        self._done.set()

    def start(self):
        self._thread.start()

    def is_alive(self):
        return self._thread.is_alive()

    def join(self, timeout=None):
        self._thread.join(timeout)

    def stop(self):
        self.stopped.set()

    async def cleanup(self):
        self.cleanup_calls += 1
        if self._hang_cleanup:
            await asyncio.sleep(30)


@pytest.fixture
def tm(monkeypatch, request):
    import bootstrap

    monkeypatch.setattr(bootstrap, "setup_runtime", lambda service: None)
    module = importlib.import_module("twitch_main")
    # main() 會替換 SIGINT／SIGTERM handler，測試結束要還原
    for sig in (signal.SIGINT, signal.SIGTERM):
        request.addfinalizer(lambda sig=sig, previous=signal.getsignal(sig): signal.signal(sig, previous))
    module._shutdown.clear()
    monkeypatch.setattr(module, "_thread", None)
    bus = MagicMock()
    monkeypatch.setattr(module, "get_bus", lambda: bus)
    # 本 process 的 runtime 已由 conftest 初始化
    monkeypatch.setattr(module.runtime, "init", lambda entry: SimpleNamespace(db=module.sqldb))
    monkeypatch.setattr(module.state, "runtime", None, raising=False)
    monkeypatch.setattr(module.sqldb, "init_cache", lambda: None)
    monkeypatch.setattr(module, "capture_exception_safe", MagicMock())
    monkeypatch.setattr(module, "flush_safe", lambda timeout=2: None)
    exits = []
    monkeypatch.setattr(module, "_hard_exit", lambda code: exits.append(code))
    module.bus = bus
    module.exits = exits
    return module


def install(monkeypatch, fake):
    monkeypatch.setattr(chatbot, "TwitchBotThread", lambda: fake)


def test_sigterm_stops_thread_and_exits_zero(tm, monkeypatch):
    fake = FakeThread()
    install(monkeypatch, fake)
    threading.Timer(0.3, lambda: tm._on_signal(15, None)).start()

    with pytest.raises(SystemExit) as info:
        tm.main()

    assert info.value.code == 0
    assert fake.stopped.is_set()
    tm.bus.start.assert_called_once_with("twitch")
    tm.bus.close.assert_called_once()
    assert tm.exits == []


def test_startup_failure_exits_nonzero_without_hanging(tm, monkeypatch):
    # thread 在 ready 之前就結束（啟動拋例外）
    fake = FakeThread(ready=False, run_for=0.2, die_on_stop=False)
    fake.abnormal = True
    install(monkeypatch, fake)
    monkeypatch.setattr(tm, "ABNORMAL_CLEANUP_TIMEOUT", 0.2)

    tm.main()

    assert tm.exits == [1]
    tm.bus.start.assert_not_called()


def test_abnormal_end_after_ready_exits_nonzero(tm, monkeypatch):
    fake = FakeThread(run_for=0.2, abnormal=True, die_on_stop=False)
    install(monkeypatch, fake)

    tm.main()

    assert tm.exits == [1]
    assert fake.cleanup_calls == 1
    tm.bus.close.assert_called_once()


def test_stuck_cleanup_still_exits_in_time(tm, monkeypatch):
    fake = FakeThread(run_for=0.1, abnormal=True, die_on_stop=False, hang_cleanup=True)
    install(monkeypatch, fake)
    monkeypatch.setattr(tm, "ABNORMAL_CLEANUP_TIMEOUT", 0.3)

    start = time.monotonic()
    tm.main()

    assert tm.exits == [1]
    assert time.monotonic() - start < 3


def test_chat_restart_resets_callback_loop_before_start(monkeypatch, sentry):
    """twitchAPI 只在 _callback_loop 為 None 時才換成新的 socket loop；不清掉，重啟後 handler 都排在已停止的舊 loop。"""
    thread = make_thread(monkeypatch)
    thread.chat._callback_loop = "stale-loop"
    seen = []

    def start():
        seen.append(thread.chat._callback_loop)
        thread.stop()

    thread.chat.start.side_effect = start

    thread._watch_chat()

    assert seen == [None]
