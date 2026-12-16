"""starlib.messaging 的請求／回應（T-06）與快取失效（T-07）：用真的 Redis，同一個 process 內建立多個 MessageBus 模擬多個 process。

共用 test_messaging 的 fixture 與 FlakyProxy。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from starlib.messaging import cache_invalidation, rpc
from starlib.messaging.cache_invalidation import invalidate, on_invalidate
from starlib.messaging.rpc import RpcHandlerError, RpcUnavailable, handle, request
from tests.messaging.helpers import (  # noqa: F401  (fixture)
    FlakyProxy,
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


@pytest.fixture(autouse=True)
def fast_extension_timings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc, "READ_BLOCK_MS", 300)
    monkeypatch.setattr(rpc, "RETRY_DELAY", 0.2)
    monkeypatch.setattr(rpc, "MAINTENANCE_INTERVAL", 0.3)
    monkeypatch.setattr(cache_invalidation, "POLL_TIMEOUT", 0.2)
    monkeypatch.setattr(cache_invalidation, "RESUBSCRIBE_INITIAL_DELAY", 0.1)


# ── 請求／回應 ───────────────────────────────────────────

SERVER = "svc-a"


async def echo(payload: dict) -> dict:
    return {"echo": payload}


@pytest.mark.parametrize("register_first", [True])
def test_request_gets_handler_result(make_bus, handler_loop, register_first):
    server, client = make_bus(), make_bus()
    if register_first:
        handle("echo", echo, handler_loop, bus=server)
        server.start(SERVER, "c1")
    else:
        server.start(SERVER, "c1")
        handle("echo", echo, handler_loop, bus=server)

    result = request(SERVER, "echo", {"x": "中文", "n": 1}, bus=client).result(10)

    assert result == {"echo": {"x": "中文", "n": 1}}


def test_service_without_handle_times_out(make_bus, monkeypatch):
    monkeypatch.setattr(rpc, "REQUEST_TIMEOUT", 1.0)
    server, client = make_bus(), make_bus()
    server.start(SERVER, "c1")

    with pytest.raises(RpcUnavailable):
        request(SERVER, "echo", {}, bus=client).result(10)


def test_handler_error_is_distinct_from_unavailable(make_bus, handler_loop):
    server, client = make_bus(), make_bus()

    async def boom(payload: dict) -> dict:
        raise ValueError("壞掉了")

    handle("boom", boom, handler_loop, bus=server)
    server.start(SERVER, "c1")

    with pytest.raises(RpcHandlerError, match="壞掉了"):
        request(SERVER, "boom", {}, bus=client).result(10)
    with pytest.raises(RpcHandlerError, match="nope"):
        request(SERVER, "nope", {}, bus=client).result(10)
    assert not issubclass(RpcHandlerError, RpcUnavailable)
    assert not issubclass(RpcUnavailable, RpcHandlerError)


def test_two_instances_each_request_handled_once(make_bus, handler_loop):
    s1, s2, client = make_bus(), make_bus(), make_bus()
    handled: list[tuple[str, int]] = []

    def make(name: str):
        async def h(payload: dict) -> dict:
            handled.append((name, payload["n"]))
            return {"n": payload["n"]}

        return h

    handle("count", make("a"), handler_loop, bus=s1)
    handle("count", make("b"), handler_loop, bus=s2)
    s1.start(SERVER, "a")
    s2.start(SERVER, "b")

    futures = [request(SERVER, "count", {"n": n}, bus=client) for n in range(10)]
    results = [f.result(10) for f in futures]

    assert results == [{"n": n} for n in range(10)]
    assert sorted(n for _, n in handled) == list(range(10))


def test_expired_request_is_dropped_without_reply(make_bus, handler_loop, raw, prefix):
    server = make_bus()
    called: list[dict] = []

    async def spy(payload: dict) -> dict:
        called.append(payload)
        return {}

    handle("spy", spy, handler_loop, bus=server)
    server.start(SERVER, "c1")
    stream = f"{prefix}:rpc:{SERVER}"
    assert wait_until(lambda: _group_info(raw, stream) is not None)

    request_id = str(uuid4())
    reply_to = f"{prefix}:rpc:reply:{request_id}"
    body = {
        "request_id": request_id,
        "method": "spy",
        "payload": {},
        "reply_to": reply_to,
        "deadline": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    }
    raw.xadd(stream, {"data": json.dumps(body)})

    def consumed() -> bool:
        info = _group_info(raw, stream)
        return info is not None and info["lag"] == 0 and info["pending"] == 0

    assert wait_until(consumed)
    assert called == []
    assert raw.exists(reply_to) == 0


def test_concurrent_requests_get_their_own_replies(make_bus, handler_loop):
    server = make_bus()
    clients = [make_bus(), make_bus()]

    async def slow_echo(payload: dict) -> dict:
        await asyncio.sleep(0.02)
        return payload

    handle("echo", slow_echo, handler_loop, bus=server)
    server.start(SERVER, "c1")

    futures = [(n, request(SERVER, "echo", {"n": n}, bus=clients[n % 2])) for n in range(20)]

    for n, future in futures:
        assert future.result(10) == {"n": n}


def _group_info(raw, stream: str) -> dict | None:
    try:
        groups = raw.xinfo_groups(stream)
    except Exception:
        return None
    return groups[0] if groups else None


# ── 快取失效 ─────────────────────────────────────────────


class KeyRecorder:
    def __init__(self) -> None:
        self.keys: list[str | None] = []

    async def __call__(self, key: str | None) -> None:
        self.keys.append(key)


def subscribers(raw, prefix: str) -> int:
    return dict(raw.pubsub_numsub(f"{prefix}:cache-invalidate")).get(f"{prefix}:cache-invalidate", 0)


def test_key_invalidation_reaches_every_instance_including_sender(make_bus, handler_loop, raw, prefix):
    a, b = make_bus(), make_bus()
    rec_a, rec_b = KeyRecorder(), KeyRecorder()
    on_invalidate("users", rec_a, handler_loop, bus=a)
    on_invalidate("users", rec_b, handler_loop, bus=b)
    assert wait_until(lambda: subscribers(raw, prefix) == 2)

    invalidate("users", "42", bus=a)

    assert wait_until(lambda: rec_a.keys == ["42"] and rec_b.keys == ["42"])


def test_handler_runs_on_registered_loop_and_error_does_not_stop_listening(make_bus, handler_loop, raw, prefix):
    bus = make_bus()
    loops: list[asyncio.AbstractEventLoop] = []

    async def flaky(key: str | None) -> None:
        loops.append(asyncio.get_running_loop())
        if key == "bad":
            raise RuntimeError("handler 故意失敗")

    on_invalidate("users", flaky, handler_loop, bus=bus)
    assert wait_until(lambda: subscribers(raw, prefix) == 1)

    invalidate("users", "bad", bus=bus)
    invalidate("users", "good", bus=bus)

    assert wait_until(lambda: len(loops) == 2)
    assert set(loops) == {handler_loop}


def test_reconnect_invalidates_every_registered_cache(make_bus, handler_loop, raw, prefix, proxy):
    p, url = proxy
    bus = make_bus(url)
    users, guilds = KeyRecorder(), KeyRecorder()
    on_invalidate("users", users, handler_loop, bus=bus)
    on_invalidate("guilds", guilds, handler_loop, bus=bus)
    assert wait_until(lambda: subscribers(raw, prefix) == 1)
    assert users.keys == [] and guilds.keys == []

    p.set_down(True)
    assert wait_until(lambda: not bus.run(_is_up(bus)).result(5), timeout=5)
    p.set_down(False)

    assert wait_until(lambda: users.keys == [None] and guilds.keys == [None], timeout=10)
    assert wait_until(lambda: subscribers(raw, prefix) == 1)
