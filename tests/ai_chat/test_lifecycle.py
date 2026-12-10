"""bot ready 時的載入：各模組的 `load()` 互不影響。"""

from __future__ import annotations

import asyncio
import logging

from starDiscord.ai_chat import lifecycle


def test_one_failing_load_does_not_stop_the_others(monkeypatch, caplog):
    loaded: list[str] = []

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(lifecycle.access, "load", boom)
    monkeypatch.setattr(lifecycle.quota, "load", lambda: loaded.append("quota"))
    monkeypatch.setattr(lifecycle.proactive_channels, "load", lambda: loaded.append("proactive"))

    with caplog.at_level(logging.ERROR):
        asyncio.run(lifecycle.on_ready())

    assert loaded == ["quota", "proactive"]
    # Sentry 的 LoggingIntegration 靠這筆 error log 送出
    assert [r.exc_info[0] for r in caplog.records if r.name == lifecycle.__name__ and r.exc_info] == [RuntimeError]
