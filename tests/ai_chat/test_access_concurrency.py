"""`access` 的記憶體集合：並行寫入與 `load()` 交錯時，結果必須與 DB 一致。DB 用假的 session。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from starlib.ai_chat import access


class _SlowSet(frozenset):
    """讓「讀舊集合、算新集合、指派」之間必定被另一個 thread 插隊。"""

    def __or__(self, other):
        time.sleep(0.05)
        return _SlowSet(frozenset(self) | other)

    def __sub__(self, other):
        time.sleep(0.05)
        return _SlowSet(frozenset(self) - other)


class _Session:
    def __init__(self, exec_=None):
        self._exec = exec_

    def exec(self, stmt):
        return SimpleNamespace(all=lambda: self._exec(stmt))

    def get(self, *args):
        return None

    def merge(self, row): ...
    def add(self, row): ...
    def execute(self, stmt): ...
    def commit(self): ...
    def rollback(self): ...


def _use(monkeypatch, session: _Session, initial: frozenset[int] = frozenset()) -> None:
    monkeypatch.setattr(access, "sqldb", SimpleNamespace(session=session))
    for attr in ("_enabled_guilds", "_disabled_channels", "_blocked_users"):
        monkeypatch.setattr(access, attr, _SlowSet(initial))


def _run_together(*calls) -> None:
    threads = [threading.Thread(target=c) for c in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)


@pytest.mark.parametrize(
    ("write", "read", "initial", "value", "expected"),
    [
        (lambda i, v: access.set_guild_enabled(i, v), access.guild_enabled, (), True, True),
        (lambda i, v: access.set_guild_enabled(i, v), access.guild_enabled, (1, 2), False, False),
        (lambda i, v: access.set_channel_enabled(9, i, v), access.channel_enabled, (), False, False),
        (lambda i, v: access.set_channel_enabled(9, i, v), access.channel_enabled, (1, 2), True, True),
        (lambda i, v: access.set_blocked(i, v), access.user_blocked, (), True, True),
        (lambda i, v: access.set_blocked(i, v), access.user_blocked, (1, 2), False, False),
    ],
    ids=["enable-guilds", "disable-guilds", "disable-channels", "enable-channels", "block", "unblock"],
)
def test_concurrent_writes_are_not_lost(monkeypatch, write, read, initial, value, expected):
    _use(monkeypatch, _Session(), frozenset(initial))

    _run_together(lambda: write(1, value), lambda: write(2, value))

    assert (read(1), read(2)) == (expected, expected)


def test_load_does_not_overwrite_a_write_made_while_loading(monkeypatch):
    loading, written = threading.Event(), threading.Event()

    def query(stmt):
        if not loading.is_set():
            loading.set()
            written.wait(0.5)
        return []

    _use(monkeypatch, _Session(query))

    def block():
        loading.wait(5)
        access.set_blocked(1, True)
        written.set()

    _run_together(access.load, block)

    assert access.user_blocked(1)


def test_load_that_fails_midway_changes_nothing(monkeypatch):
    """開放清單換了、封鎖清單卻沒讀到，被封鎖的人就會得到回應。"""
    calls = []

    def query(stmt):
        calls.append(stmt)
        if len(calls) == 3:
            raise RuntimeError("db down")
        return [1]

    _use(monkeypatch, _Session(query))

    with pytest.raises(RuntimeError):
        access.load()

    assert not access.guild_enabled(1)
