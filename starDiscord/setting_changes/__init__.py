"""設定寫入的共用服務：後台與 AI 對話都經這裡寫入伺服器設定，驗證與衝突規則只有一份。

阻塞工作不用事件迴圈的預設 executor（AI 對話在用）：DB 寫入與外部訂閱各有自己的小 executor。
訂閱最長約 70 秒，分開才不會讓 DB 寫入排在它後面。DB 的上限同時保護 bot 共用的連線池。
MCSM 呼叫也有自己的 executor：MCSM 慢的時候不佔住 DB 寫入與 AI 對話用的 executor。每次只佔 worker 一個 HTTP 請求，
等待伺服器狀態在 async 層做。
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from starlib.threads import run_blocking

_db_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="setting-db")
_subscribe_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="setting-subscribe")
_mcsm_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="setting-mcsm")


async def run_db[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    return await run_blocking(_db_executor, fn, *args, **kwargs)


async def run_subscribe[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    return await run_blocking(_subscribe_executor, fn, *args, **kwargs)


async def run_mcsm[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    return await run_blocking(_mcsm_executor, fn, *args, **kwargs)
