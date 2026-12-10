"""bot ready 時載入 AI 對話的記憶體狀態。之後的卡只實作各自模組的 `load()`，不改這裡。"""

from __future__ import annotations

from starlib.ai_chat import access, proactive_channels, quota

from . import off_loop


async def on_ready() -> None:
    for load in (access.load, quota.load, proactive_channels.load):
        await off_loop(load)
