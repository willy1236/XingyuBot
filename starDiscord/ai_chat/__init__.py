"""Discord 端的 AI 對話管線：觸發判斷、context、呼叫模型、回覆。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from starlib.database import sqldb


async def off_loop[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """在 thread 執行會查 DB 的同步函式，結束時釋放該 thread 的 session。"""

    def run() -> R:
        try:
            return fn(*args, **kwargs)
        finally:
            sqldb.release_session()

    return await asyncio.to_thread(run)
