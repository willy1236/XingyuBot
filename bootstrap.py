"""兩個入口（main、twitch_main）共用的啟動設定。

必須在匯入 py-cord、twitchAPI 與 starlib 之前呼叫 setup_runtime()：
asyncio 的 monkey-patch 與 warning 壓制要先生效，Sentry 要在其他模組的 logger 建立前初始化。
"""

import asyncio
import inspect
import logging
import sys
import warnings

import structlog

from sentry_bootstrap import (
    AI_ROUTE_PREFIX,
    ai_message_template,
    ai_record_location,
    format_private_exception,
    init_sentry,
    is_ai_private,
    is_ai_route,
)


def _exception_in(exc_info) -> BaseException | None:
    if not exc_info:
        return None
    if isinstance(exc_info, BaseException):
        return exc_info
    return (exc_info if isinstance(exc_info, tuple) else sys.exc_info())[1]


def format_exc_info(logger, method_name: str, event_dict):
    """同 structlog 的 `format_exc_info`；AI 對話的紀錄照 `sentry_bootstrap` 的白名單重建。"""
    exc = _exception_in(event_dict.get("exc_info"))
    if not is_ai_private(exc):
        return structlog.processors.format_exc_info(logger, method_name, event_dict)
    record = event_dict.get("_record")
    kept = {k: v for k, v in event_dict.items() if k in {"level", "logger", "timestamp", "_record", "_from_structlog"}}
    kept["event"] = ai_message_template(record.msg if record is not None else event_dict.get("event"))
    if record is not None:
        kept["location"] = ai_record_location(record)
    if exc is not None:
        kept["exception"] = format_private_exception(exc)
    return kept


class _RedactRecord(logging.Filter):
    """給自帶 handler、不經 structlog 的 logger：`Formatter` 會沿用先填好的 `exc_text`。"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = _exception_in(record.exc_info)
        if is_ai_private(exc):
            record.msg, record.args = ai_message_template(record.msg), ()
            record.__dict__.pop("color_message", None)
            if exc is not None:
                record.exc_text = format_private_exception(exc)
        return True


class _AIRouteAccess(logging.Filter):
    """uvicorn 的存取紀錄：AI 後台路由只留路由模板與狀態碼。改在 logger 上，Sentry 的麵包屑看到的也是改過的。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and is_ai_route(str(args[2])):
            record.args = ("-", args[1], _route_template(str(args[2])), args[3], args[4])
        return True


def _route_template(path: str) -> str:
    # 延遲 import：logging 設定早於網站模組載入，Twitch process 沒有這些路由
    from urllib.parse import unquote

    path = unquote(path.split("?", 1)[0])
    # 從各 router 取模板：`app.routes` 只放子 router，沒有攤平的路由
    for name, module in list(sys.modules.items()):
        if name.startswith("starServer.dashboard.ops_ai"):
            for route in module.router.routes:
                if route.path_regex.match(path):
                    return route.path
    return f"{AI_ROUTE_PREFIX}…"


def log_formatter() -> structlog.stdlib.ProcessorFormatter:
    shared_processors = [
        structlog.contextvars.merge_contextvars,  # 合併上下文變數
        structlog.processors.add_log_level,  # 加入日誌等級 (info, warn 等)
        structlog.stdlib.add_logger_name,  # 加入 logger 名稱
        structlog.stdlib.ExtraAdder(),  # 加入額外的上下文資訊（如函式名稱、行號等）
        structlog.processors.TimeStamper(fmt="%Y-%m-%dT%H:%M:%S.%f%z", utc=False),  # 加入 ISO 時間戳記
        format_exc_info,  # 格式化異常資訊
    ]
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processor=structlog.dev.ConsoleRenderer(colors=True),
    )


def _setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(log_formatter())
    logging.basicConfig(handlers=[handler], level=logging.ERROR)
    install_log_filters()


def install_log_filters() -> None:
    # uvicorn 的 logger 有自己的 handler、不往上傳
    logging.getLogger("uvicorn.error").addFilter(_RedactRecord())
    logging.getLogger("uvicorn.access").addFilter(_AIRouteAccess())


def setup_runtime(service: str) -> None:
    """套用 asyncio 修正與 warning 壓制、設定 logging、初始化 Sentry。"""
    asyncio.iscoroutinefunction = (
        inspect.iscoroutinefunction
    )  # 修正 asyncio.iscoroutinefunction 在 Python 3.11 之後的行為，避免第三方套件出現警告

    # 壓制所有第三方套件（虛擬環境 .venv 中）的棄用警告
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    warnings.filterwarnings("ignore", category=UserWarning, module=".*")
    logging.captureWarnings(False)

    init_sentry(service=service)

    from starlib.settings import get_settings

    try:
        log_level = get_settings().LOG_LEVEL
    except RuntimeError:
        # 設定格式錯誤由 runtime.init() 回報（exit 1、log、Sentry）
        log_level = "INFO"

    _setup_logging()
    logging.getLogger("starDiscord").setLevel(log_level)
    logging.getLogger("starlib").setLevel(log_level)
    logging.getLogger("starServer.twitch_chatbot").setLevel(log_level)
    logging.getLogger("starServer.bot_website").setLevel(log_level)
    logging.getLogger("py.warnings").setLevel(logging.ERROR)
    logging.getLogger("discord").setLevel(logging.WARNING)
