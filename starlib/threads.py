"""在 thread 執行同步的阻塞工作。"""

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import Executor

from .database import sqldb


async def run_blocking[**P, R](executor: Executor | None, fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """在 `executor`（None 為事件迴圈的預設 executor）執行，結束時釋放該 thread 的 DB session。"""

    def run() -> R:
        try:
            return fn(*args, **kwargs)
        finally:
            sqldb.release_session()

    # run_in_executor 不帶 contextvars
    return await asyncio.get_running_loop().run_in_executor(executor, contextvars.copy_context().run, run)


async def off_loop[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    return await run_blocking(None, fn, *args, **kwargs)
