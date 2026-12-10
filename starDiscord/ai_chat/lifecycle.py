"""bot ready 時載入 AI 對話的記憶體狀態。之後的卡只實作各自模組的 `load()`，不改這裡。"""

from __future__ import annotations

import logging

from starlib.ai_chat import access, proactive_channels, quota

from . import off_loop

_log = logging.getLogger(__name__)


async def on_ready() -> None:
    for load in (access.load, quota.load, proactive_channels.load):
        try:
            await off_loop(load)
        except Exception:
            _log.exception("AI chat state load failed: %s", load.__module__)
