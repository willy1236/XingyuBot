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

from sentry_bootstrap import format_private_exception, init_sentry, is_ai_private


def _exception_in(exc_info) -> BaseException | None:
    if not exc_info:
        return None
    if isinstance(exc_info, BaseException):
        return exc_info
    return (exc_info if isinstance(exc_info, tuple) else sys.exc_info())[1]


def format_exc_info(logger, method_name: str, event_dict):
    """同 structlog 的 `format_exc_info`；AI 對話情境的紀錄只留訊息首行、數字欄位、呼叫位置與例外類別。"""
    exc = _exception_in(event_dict.get("exc_info"))
    if not is_ai_private(exc):
        return structlog.processors.format_exc_info(logger, method_name, event_dict)
    record = event_dict.get("_record")
    kept = {
        key: value
        for key, value in event_dict.items()
        if key in {"level", "logger", "timestamp", "_record", "_from_structlog"}
        or isinstance(value, int | float | None)
    }
    kept.pop("exc_info", None)
    # 用樣板而不是組好的訊息：參數可能帶原文
    kept["event"] = str(record.msg if record is not None else event_dict.get("event")).split("\n", 1)[0]
    if exc is not None:
        kept["exception"] = format_private_exception(exc)
    return kept


class _RedactTraceback(logging.Filter):
    """給自帶 handler、不經 structlog 的 logger：`Formatter` 會沿用先填好的 `exc_text`。"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = _exception_in(record.exc_info)
        if exc is not None and is_ai_private(exc):
            record.exc_text = format_private_exception(exc)
        return True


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
    # uvicorn 的錯誤 logger 有自己的 handler、不往上傳
    logging.getLogger("uvicorn.error").addFilter(_RedactTraceback())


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
