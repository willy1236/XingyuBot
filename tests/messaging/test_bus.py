"""starlib.messaging 事件廣播：用真的 Redis，同一個 process 內建立多個 MessageBus 模擬多個 process。

每個測試用不重複的 key 前綴，結束時刪掉；時間相關的常數（維護週期、收回門檻、重連退避）縮短後測行為。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import redis
from pydantic import field_validator

from starlib.messaging import BusEvent, BusUnavailable, Delivery
from starlib.messaging import bus as bus_module
from starlib.messaging import connection as connection_module
from tests.messaging.helpers import (  # noqa: F401  (fixture)
    FlakyProxy,
    LoopThread,
    _is_up,
    fast_timings,
    handler_loop,
    make_bus,
    prefix,
    proxy,
    raw,
    redis_url,
    wait_until,
)

pytestmark = pytest.mark.integration

SERVICE = "svc"
OTHER_SERVICE = "other"


class Ping(BusEvent):
    event_type = "test.messaging.ping"
    ttl = timedelta(minutes=10)
    receivers = (SERVICE, OTHER_SERVICE)

    n: int
    text: str = ""


class ShortLived(BusEvent):
    event_type = "test.messaging.short"
    ttl = timedelta(seconds=1)
    receivers = (SERVICE,)

    n: int


class Picky(BusEvent):
    """validator 對 n=13 拋出 pydantic 不會包裝的例外。"""

    event_type = "test.messaging.picky"
    ttl = timedelta(minutes=10)
    receivers = (SERVICE,)

    n: int

    @field_validator("n")
    @classmethod
    def _no_thirteen(cls, value: int) -> int:
        if value == 13:
            raise LookupError("13")
        return value


def now() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
def sentry(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"exception": [], "message": [], "handler": []}
    monkeypatch.setattr(connection_module, "capture_exception_safe", lambda exc, **kw: calls["exception"].append(exc))
    monkeypatch.setattr(connection_module, "capture_message_safe", lambda msg, **kw: calls["message"].append(msg))
    monkeypatch.setattr(bus_module, "capture_exception_safe", lambda exc, **kw: calls["handler"].append(exc))
    return calls


class Recorder:
    """收事件的 handler，記下事件、Delivery 與執行的 loop。"""

    def __init__(self, block: threading.Event | None = None, fail: bool = False) -> None:
        self.received: list[tuple[BusEvent, Delivery, asyncio.AbstractEventLoop]] = []
        self.block = block
        self.fail = fail
        self.started = threading.Event()

    async def __call__(self, event: BusEvent, delivery: Delivery) -> None:
        self.received.append((event, delivery, asyncio.get_running_loop()))
        self.started.set()
        if self.block is not None:
            while not self.block.is_set():
                await asyncio.sleep(0.02)
        if self.fail:
            raise RuntimeError("handler 故意失敗")

    @property
    def ns(self) -> list[int]:
        return [event.n for event, _, _ in self.received]  # type: ignore[attr-defined]


def stream(prefix: str, event_cls: type[BusEvent]) -> str:
    return f"{prefix}:events:{event_cls.event_type}"


def pending_count(raw: redis.Redis, prefix: str, event_cls: type[BusEvent], group: str = SERVICE) -> int:
    try:
        return raw.xpending(stream(prefix, event_cls), group)["pending"]
    except redis.ResponseError:
        return 0


# ── 基本收發 ─────────────────────────────────────────────


def test_handler_receives_same_event_on_registered_loop(make_bus, handler_loop):
    sender, receiver = make_bus(), make_bus()
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")

    event = Ping(occurred_at=now(), n=1, text="中文 ok")
    sender.publish(event)

    assert wait_until(lambda: rec.received)
    got, delivery, loop = rec.received[0]
    assert got == event
    assert delivery == Delivery(redelivered=False)
    assert loop is handler_loop


def test_publish_from_other_threads_and_loops_does_not_block(make_bus, handler_loop):
    sender, receiver = make_bus(), make_bus()
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")

    durations: list[float] = []

    def timed_publish(n: int) -> None:
        started = time.monotonic()
        sender.publish(Ping(occurred_at=now(), n=n))
        durations.append(time.monotonic() - started)

    threads = [threading.Thread(target=timed_publish, args=(n,)) for n in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    async def from_loop() -> None:
        timed_publish(3)

    asyncio.run_coroutine_threadsafe(from_loop(), handler_loop).result(5)
    asyncio.run(from_loop())
    timed_publish(5)

    assert wait_until(lambda: len(rec.received) == 6)
    assert sorted(rec.ns) == [0, 1, 2, 3, 3, 5]
    assert max(durations) < 1


def test_same_service_once_each_service_once(make_bus, handler_loop):
    sender = make_bus()
    a1, a2, b = make_bus(), make_bus(), make_bus()
    rec_a1, rec_a2, rec_b = Recorder(), Recorder(), Recorder()
    a1.subscribe(Ping, rec_a1, handler_loop)
    a2.subscribe(Ping, rec_a2, handler_loop)
    b.subscribe(Ping, rec_b, handler_loop)
    a1.start(SERVICE, "a1")
    a2.start(SERVICE, "a2")
    b.start(OTHER_SERVICE, "b1")

    for n in range(10):
        sender.publish(Ping(occurred_at=now(), n=n))

    assert wait_until(lambda: len(rec_a1.received) + len(rec_a2.received) == 10 and len(rec_b.received) == 10)
    time.sleep(0.5)
    assert sorted(rec_a1.ns + rec_a2.ns) == list(range(10))
    assert sorted(rec_b.ns) == list(range(10))


# ── 補送與時效 ───────────────────────────────────────────


def test_backlog_after_restart_respects_ttl(make_bus, handler_loop):
    sender = make_bus()
    first = make_bus()
    first.subscribe(Ping, Recorder(), handler_loop)
    first.start(SERVICE, "c1")
    time.sleep(0.3)
    first.close()

    sender.publish(Ping(occurred_at=now(), n=1))
    sender.publish(Ping(occurred_at=now() - timedelta(minutes=11), n=2))
    time.sleep(0.3)

    restarted = make_bus()
    rec = Recorder()
    restarted.subscribe(Ping, rec, handler_loop)
    restarted.start(SERVICE, "c1")

    assert wait_until(lambda: rec.received)
    time.sleep(0.5)
    assert rec.ns == [1]


def test_killed_during_handler_is_redelivered(make_bus, handler_loop, raw, prefix):
    sender = make_bus()
    first = make_bus()
    stuck = Recorder(block=threading.Event())
    first.subscribe(Ping, stuck, handler_loop)
    first.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert stuck.started.wait(5)

    first.close(timeout=1)
    assert pending_count(raw, prefix, Ping) == 1

    restarted = make_bus()
    rec = Recorder()
    restarted.subscribe(Ping, rec, handler_loop)
    restarted.start(SERVICE, "c1")

    assert wait_until(lambda: rec.received)
    assert rec.received[0][1] == Delivery(redelivered=True)
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)


def test_handler_cancelled_on_its_loop_leaves_event_pending_and_redelivers(make_bus, handler_loop, raw, prefix):
    """handler 執行到一半被它自己的 loop 取消（例如收到信號時 py-cord 取消所有 task）：事件不 ack，下次啟動重送。"""
    sender, first = make_bus(), make_bus()
    stuck = Recorder(block=threading.Event())
    first.subscribe(Ping, stuck, handler_loop)
    first.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert stuck.started.wait(5)

    def cancel_all() -> None:
        for task in asyncio.all_tasks(handler_loop):
            task.cancel()

    handler_loop.call_soon_threadsafe(cancel_all)
    time.sleep(1)
    assert pending_count(raw, prefix, Ping) == 1
    first.close(timeout=1)

    restarted = make_bus()
    rec = Recorder()
    restarted.subscribe(Ping, rec, handler_loop)
    restarted.start(SERVICE, "c1")
    assert wait_until(lambda: rec.received)
    assert rec.received[0][1] == Delivery(redelivered=True)
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)


def test_unacked_event_is_not_reprocessed_in_a_hot_loop(make_bus, handler_loop, raw, prefix):
    """handler 自己讓 CancelledError 傳出來（不 ack）：重啟讀回 backlog 時，每次啟動只處理一次，不會一直讀回同一筆。"""
    runs: list[int] = []

    async def cancelling(event: BusEvent, delivery: Delivery) -> None:
        runs.append(1)
        raise asyncio.CancelledError

    sender, first = make_bus(), make_bus()
    first.subscribe(Ping, cancelling, handler_loop)
    first.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: runs)
    first.close(timeout=1)
    assert pending_count(raw, prefix, Ping) == 1

    runs.clear()
    restarted = make_bus()
    restarted.subscribe(Ping, cancelling, handler_loop)
    restarted.start(SERVICE, "c1")
    assert wait_until(lambda: runs)
    time.sleep(1.5)
    assert len(runs) == 1


def test_reload_order_with_event_in_flight_processes_it_once(make_bus, handler_loop, raw, prefix):
    """py-cord 的 /reload：先 unsubscribe 舊 handler 再 subscribe 新的，且舊 handler 正在處理事件。
    進行中的事件由舊 handler 跑完並 ack，只處理一次；之後的事件交給新 handler。"""
    sender, receiver = make_bus(), make_bus()
    release = threading.Event()
    old, new = Recorder(block=release), Recorder()
    receiver.subscribe(Ping, old, handler_loop)
    receiver.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert old.started.wait(5)

    receiver.unsubscribe(Ping, old)
    receiver.subscribe(Ping, new, handler_loop)
    time.sleep(0.5)
    release.set()
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)

    sender.publish(Ping(occurred_at=now(), n=2))
    assert wait_until(lambda: new.ns == [2])
    time.sleep(0.5)
    assert old.ns == [1]
    assert new.ns == [2]


def test_event_read_after_unsubscribe_is_not_acked_and_redelivered_on_resubscribe(
    make_bus, handler_loop, raw, prefix, monkeypatch
):
    """reader 還卡在 XREADGROUP 時取消訂閱，之後才到的事件被讀進待確認清單：不處理也不 ack，重新 subscribe 後讀回。"""
    monkeypatch.setattr(bus_module, "READ_BLOCK_MS", 3000)
    sender, receiver = make_bus(), make_bus()
    first = Recorder()
    receiver.subscribe(Ping, first, handler_loop)
    receiver.start(SERVICE, "c1")
    time.sleep(0.5)  # reader 進入阻塞讀取

    receiver.unsubscribe(Ping, first)
    time.sleep(0.2)
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 1)
    assert not first.received

    second = Recorder()
    receiver.subscribe(Ping, second, handler_loop)
    assert wait_until(lambda: second.ns == [1])
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)


def test_unsubscribe_with_replaced_handler_does_nothing(make_bus, handler_loop):
    """/reload 時新 Cog 已取代舊 handler，舊 Cog 的 unsubscribe 不能把新的拿掉。"""
    sender, receiver = make_bus(), make_bus()
    old, new = Recorder(), Recorder()
    receiver.subscribe(Ping, old, handler_loop)
    receiver.subscribe(Ping, new, handler_loop)
    receiver.start(SERVICE, "c1")
    receiver.unsubscribe(Ping, old)
    time.sleep(0.5)
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: new.received)
    assert not old.received


def test_handler_exception_is_reported_and_acked(make_bus, handler_loop, raw, prefix, sentry):
    sender, receiver = make_bus(), make_bus()
    rec = Recorder(fail=True)
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")

    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: sentry["handler"])
    assert isinstance(sentry["handler"][0], RuntimeError)
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)

    receiver.close()
    restarted = make_bus()
    rec2 = Recorder()
    restarted.subscribe(Ping, rec2, handler_loop)
    restarted.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=2))
    assert wait_until(lambda: rec2.received)
    time.sleep(0.3)
    assert rec2.ns == [2]


def test_malformed_messages_are_acked_and_skipped(make_bus, handler_loop, raw, prefix, caplog):
    sender, receiver = make_bus(), make_bus()
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")
    time.sleep(0.3)

    key = stream(prefix, Ping)
    occurred = now().isoformat()
    with caplog.at_level(logging.WARNING, logger="starlib.messaging.bus"):
        raw.xadd(key, {"other": "x"})  # 沒有 data 欄位
        raw.xadd(key, {"data": "不是 json"})
        raw.xadd(key, {"data": json.dumps({"event_type": "test.messaging.short", "occurred_at": occurred, "n": 1})})
        raw.xadd(key, {"data": json.dumps({"event_type": Ping.event_type, "occurred_at": occurred})})  # 缺 n
        raw.xadd(
            key,
            {"data": json.dumps({"event_type": Ping.event_type, "occurred_at": occurred, "n": 5, "extra": [1, 2]})},
        )
        sender.publish(Ping(occurred_at=now(), n=6))

        assert wait_until(lambda: rec.ns == [5, 6])
        assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)
    assert sum("略過" in r.getMessage() for r in caplog.records) == 4


# ── 過期清除與收回 ───────────────────────────────────────


def test_trimmed_pending_event_is_acked(make_bus, handler_loop, raw, prefix):
    sender = make_bus()
    first = make_bus()
    stuck = Recorder(block=threading.Event())
    first.subscribe(ShortLived, stuck, handler_loop)
    first.start(SERVICE, "c1")
    sender.publish(ShortLived(occurred_at=now(), n=1))
    assert stuck.started.wait(5)
    first.close(timeout=1)

    key = stream(prefix, ShortLived)
    assert wait_until(lambda: raw.xlen(key) == 0, timeout=5)
    assert pending_count(raw, prefix, ShortLived) == 1

    restarted = make_bus()
    rec = Recorder()
    restarted.subscribe(ShortLived, rec, handler_loop)
    restarted.start(SERVICE, "c1")
    assert wait_until(lambda: pending_count(raw, prefix, ShortLived) == 0)
    assert rec.received == []


def test_long_handler_not_reclaimed_but_dead_consumer_is(make_bus, handler_loop, raw, prefix, monkeypatch):
    monkeypatch.setattr(bus_module, "CLAIM_MIN_IDLE_MS", 500)
    sender = make_bus()

    dead = make_bus()
    dead.subscribe(Ping, Recorder(block=threading.Event()), handler_loop)
    dead.start(SERVICE, "dead")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 1)
    dead.close(timeout=1)

    release = threading.Event()
    rec = Recorder(block=release)
    alive = make_bus()
    alive.subscribe(Ping, rec, handler_loop)
    alive.start(SERVICE, "alive")
    sender.publish(Ping(occurred_at=now(), n=2))

    # 自己正在處理的 n=2 執行超過收回門檻好幾倍，也不會被自己收回
    assert wait_until(lambda: rec.received)
    time.sleep(2)
    release.set()

    assert wait_until(lambda: sorted(rec.ns) == [1, 2])
    time.sleep(1)
    assert sorted(rec.ns) == [1, 2]
    deliveries = {event.n: delivery for event, delivery, _ in rec.received}  # type: ignore[attr-defined]
    assert deliveries[1] == Delivery(redelivered=True)
    assert deliveries[2] == Delivery(redelivered=False)
    assert wait_until(lambda: pending_count(raw, prefix, Ping) == 0)


def test_group_recreated_after_data_loss(make_bus, handler_loop, raw, prefix):
    sender, receiver = make_bus(), make_bus()
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: rec.ns == [1])

    # 模擬 FLUSHALL：只刪這個測試的 key，不動本機其他資料
    raw.delete(*raw.scan_iter(f"{prefix}:*"))
    time.sleep(0.5)
    sender.publish(Ping(occurred_at=now(), n=2))
    assert wait_until(lambda: rec.ns == [1, 2], timeout=10)


# ── 連不上 Redis ─────────────────────────────────────────


def test_redis_down_then_recovers(make_bus, handler_loop, proxy, sentry):
    p, url = proxy
    p.set_down(True)
    sender, receiver = make_bus(url), make_bus(url)
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)

    started = time.monotonic()
    sender.publish(Ping(occurred_at=now(), n=1))
    receiver.start(SERVICE, "c1")
    assert time.monotonic() - started < 1
    with pytest.raises(BusUnavailable):
        sender.run(sender.get_client()).result(5)

    p.set_down(False)
    assert wait_until(lambda: sender.run(_is_up(sender)).result(5), timeout=5)
    assert wait_until(lambda: receiver.run(_is_up(receiver)).result(5), timeout=5)
    time.sleep(0.5)
    sender.publish(Ping(occurred_at=now(), n=2))
    assert wait_until(lambda: rec.ns == [2])


def test_sentry_reports_only_state_changes(make_bus, handler_loop, proxy, sentry, caplog):
    p, url = proxy
    sender, receiver = make_bus(url), make_bus(url)
    rec = Recorder()
    receiver.subscribe(Ping, rec, handler_loop)
    receiver.start(SERVICE, "c1")
    sender.publish(Ping(occurred_at=now(), n=1))
    assert wait_until(lambda: rec.ns == [1])

    p.set_down(True)
    assert wait_until(lambda: not sender.run(_is_up(sender)).result(5), timeout=5)
    with caplog.at_level(logging.WARNING, logger="starlib.messaging"):
        for n in range(5):
            sender.publish(Ping(occurred_at=now(), n=10 + n))
        time.sleep(1.5)
    assert any("丟棄" in r.getMessage() for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records)

    p.set_down(False)
    assert wait_until(lambda: sender.run(_is_up(sender)).result(5), timeout=5)
    assert wait_until(lambda: receiver.run(_is_up(receiver)).result(5), timeout=5)
    time.sleep(0.5)
    sender.publish(Ping(occurred_at=now(), n=2))
    assert wait_until(lambda: 2 in rec.ns)

    # 兩個 bus 各自追蹤連線：每個 bus 一次斷線、一次恢復
    assert len(sentry["exception"]) == 2
    assert sentry["message"] == ["Redis 連線恢復", "Redis 連線恢復"]
