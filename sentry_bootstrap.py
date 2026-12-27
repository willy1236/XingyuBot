import asyncio
import functools
import logging
import os
import re
import traceback
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

try:
    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
    from sentry_sdk.integrations.threading import ThreadingIntegration
except ImportError:  # pragma: no cover - fallback for environments without sentry-sdk installed
    sentry_sdk = None

    class LoggingIntegration:  # type: ignore[override]
        def __init__(self, *args, **kwargs):
            del args, kwargs

    class AsyncioIntegration:  # type: ignore[override]
        pass

    class SqlalchemyIntegration:  # type: ignore[override]
        pass

    class ThreadingIntegration:  # type: ignore[override]
        pass


_SCRUB_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    # send_default_pii 開啟時 SDK 會把每個 cookie 原文放進 request.cookies
    "cookies",
    "access_token",
    "refresh_token",
    "jwt",
    "password",
    "passwd",
    "secret",
    "api_key",
}

_SCRUB_SUBSTRINGS = ("token", "secret", "password", "passwd", "api_key", "apikey", "api-key", "auth", "dsn")

# 指令列帶入的金鑰參數（如 rettiwt -k "<key>"），會出現在區域變數與 subprocess breadcrumbs 中
_SECRET_ARG_PATTERN = re.compile(r"""((?:^|\s)(?:-k|--key|--api-key)\s+)("[^"]*"|'[^']*'|\S+)""")
# 指令列表的 repr（如 subprocess 例外訊息中的 ['rettiwt', '-k', '<key>']）
_SECRET_ARG_LIST_PATTERN = re.compile(r"""((["'])(?:-k|--key|--api-key)\2,\s*)("[^"]*"|'[^']*')""")

# 資料庫錯誤訊息帶 SQL 參數與驅動回報的資料值（session ID、sid）。例外本身整段遮蔽；
# 寫進 log 訊息與 breadcrumb 的文字，從驅動或 SQL 段落開始截掉
_DB_ERROR_MODULES = ("sqlalchemy", "psycopg")
_DB_MESSAGE_PATTERN = re.compile(r"(\(psycopg[\w.]*\)\s|\[(?:SQL|parameters): ).*", re.DOTALL)

# 只截斷使用者附加資料中的長文字（如 Discord 訊息內容），不動事件本身的錯誤訊息與 breadcrumbs
_TRUNCATE_SECTIONS = {"extra"}

_SENTRY_INITIALIZED = False
#: Sentry 設定無法使用的原因，由 runtime.init() 當成啟動錯誤回報
config_error: str | None = None


# ── AI 對話情境 ───────────────────────────────────────────
# AI 對話路徑上的例外訊息、區域變數與 log 參數含對話原文、成員記憶、相處方式與 prompt。用途由入口標明，
# 不從堆疊、logger 或 SDK 名稱推斷：同一個 DB 層與 SDK 也服務其他功能。contextvar 會跟著 task、
# `asyncio.to_thread`、`off_loop`、`run_coroutine_threadsafe` 走；直接用 `run_in_executor` 要自己 `copy_context`。

_ai_context: ContextVar[bool] = ContextVar("xingyu_ai_context", default=False)
#: 離開情境後才被記錄的例外（指令錯誤處理、HTTP 框架）靠這個屬性認出來
_PRIVATE_ATTR = "_xingyu_ai_private"
_REDACTED = "[Filtered]"
#: AI 對話的後台路由；網址含成員 ID 與相處方式的 ref
AI_ROUTE_PREFIX = "/dashboard/ops/ai/"


def is_ai_route(url: str) -> bool:
    """網址或請求路徑是不是 AI 後台路由。只看 path 的開頭：query 可能帶著這個前綴（登入頁的 `next`）。"""
    return unquote(urlsplit(url).path).startswith(AI_ROUTE_PREFIX)


@contextmanager
def ai_context() -> Iterator[None]:
    token = _ai_context.set(True)
    try:
        yield
    except BaseException as exc:
        _set_flag(exc, _PRIVATE_ATTR)
        raise
    finally:
        _ai_context.reset(token)


def ai_entry[**P, R](fn: Callable[P, Coroutine[Any, Any, R]]) -> Callable[P, Coroutine[Any, Any, R]]:
    """AI 對話的 async 入口：整個呼叫在 `ai_context` 內。"""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with ai_context():
            return await fn(*args, **kwargs)

    wrapper.__ai_entry__ = True  # type: ignore[attr-defined]
    return wrapper


async def ai_request() -> AsyncIterator[None]:
    """AI 後台路由的 FastAPI 依賴。"""
    with ai_context():
        yield


def require_ai_context() -> None:
    """模型工廠呼叫：入口漏標時直接失敗，不讓對話原文走到沒有遮蔽的錯誤回報。"""
    if not _ai_context.get():
        raise RuntimeError("AI 入口沒有標情境：用 sentry_bootstrap 的 ai_entry、ai_context 或 ai_request")


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop(0)
        if current is None or current in chain:
            continue
        chain.append(current)
        pending.append(current.__cause__ or (None if current.__suppress_context__ else current.__context__))
        pending.extend(getattr(current, "exceptions", ()))
    return chain


def is_ai_private(exc: BaseException | None) -> bool:
    """目前在 AI 情境，或例外（含例外鏈）是從 AI 情境丟出來的。"""
    return _ai_context.get() or (
        exc is not None and any(getattr(e, _PRIVATE_ATTR, False) for e in _exception_chain(exc))
    )


def _code_path(filename: str) -> str:
    """專案內的檔案用相對路徑，其他只留檔名：完整路徑含本機帳號。"""
    path = Path(filename)
    root = _project_root()
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name


# ── AI 紀錄的白名單 ───────────────────────────────────────
# AI 對話的紀錄不是「刪掉敏感欄位」，而是只挑下列幾樣重建：例外類別、程式位置、log 訊息樣板。
# Sentry、本機 log、Discord 回報都從這裡取，新增的欄位預設就不會出去。


def ai_message_template(message: object) -> str:
    """log 的訊息樣板（參數不套進去）；不是字串的（直接記例外物件）只留型別。"""
    return message.split("\n", 1)[0] if isinstance(message, str) else type(message).__name__


def ai_record_location(record: logging.LogRecord) -> str:
    return f"{_code_path(record.pathname)}:{record.lineno} in {record.funcName}"


def format_private_exception(exc: BaseException) -> str:
    """例外鏈上每一個的類別與呼叫位置；沒有例外訊息、原始碼行與區域變數。"""
    lines: list[str] = []
    for item in reversed(_exception_chain(exc)):
        lines.append(f"{type(item).__module__}.{type(item).__qualname__}")
        lines.extend(
            f"  {_code_path(frame.f_code.co_filename)}:{lineno} in {frame.f_code.co_name}"
            for frame, lineno in traceback.walk_tb(item.__traceback__)
        )
    return "\n".join(lines)


_EVENT_KEYS = ("event_id", "timestamp", "level", "release", "environment", "platform", "logger")
_FRAME_KEYS = ("filename", "function", "module", "lineno", "in_app")


def _rebuild_exception(value: dict[str, Any]) -> dict[str, Any]:
    kept = {key: value[key] for key in ("type", "module") if key in value}
    kept["value"] = _REDACTED
    if mechanism := value.get("mechanism"):
        kept["mechanism"] = {key: mechanism[key] for key in ("type", "handled") if key in mechanism}
    if frames := (value.get("stacktrace") or {}).get("frames"):
        kept["stacktrace"] = {"frames": [{k: f[k] for k in _FRAME_KEYS if k in f} for f in frames]}
    return kept


def _rebuild_ai_event(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    kept = {key: event[key] for key in _EVENT_KEYS if key in event}
    if values := (event.get("exception") or {}).get("values"):
        kept["exception"] = {"values": [_rebuild_exception(value) for value in values]}
    if record := hint.get("log_record"):
        kept["logentry"] = {"message": ai_message_template(record.msg), "params": []}
        kept["extra"] = {"location": ai_record_location(record)}
    return kept


def before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    # 麵包屑會附在之後任何事件上，AI 的整筆不留
    return None if is_ai_private(_exception_of(hint)) else crumb


def before_send_transaction(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    # 效能追蹤帶網址與各段呼叫的內容；AI 的路由整筆不送
    del hint
    url = (event.get("request") or {}).get("url") or ""
    return None if is_ai_private(None) or is_ai_route(url) else _sanitize_data(event)


def _project_root() -> Path:
    return Path(__file__).resolve().parent


def _resolve_env_file() -> Path | None:
    app_env = os.getenv("APP_ENV", "development").strip()
    env_file = _project_root() / f".env.{app_env}"
    if env_file.exists():
        return env_file

    fallback_file = _project_root() / ".env"
    if fallback_file.exists():
        return fallback_file

    return None


def _load_env_map() -> dict[str, str]:
    env_file = _resolve_env_file()
    if env_file is None:
        return {}

    try:
        data = dotenv_values(env_file)
    except OSError, UnicodeError:
        # env 檔讀不到由設定載入層回報；這裡只退回環境變數
        return {}
    return {str(k): str(v) for k, v in data.items() if k and v is not None}


def _read_setting(key: str, default: str | None = None) -> str | None:
    if key in os.environ:
        return os.environ[key]

    return _load_env_map().get(key, default)


def _read_bool(key: str, default: bool) -> bool:
    value = _read_setting(key)
    if value is None:
        return default

    return value.strip().lower() in {"1", "true", "yes", "on"}


def _read_float(key: str, default: float) -> float:
    value = _read_setting(key)
    if value is None:
        return default

    try:
        return float(value)
    except ValueError:
        return default


def _is_sensitive_key(key: str) -> bool:
    key_lower = key.lower()
    return key_lower in _SCRUB_KEYS or any(part in key_lower for part in _SCRUB_SUBSTRINGS)


def _sanitize_data(data: Any, *, truncate: bool = False) -> Any:
    if isinstance(data, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in data.items():
            key = str(k)
            if _is_sensitive_key(key):
                sanitized[key] = "[Filtered]"
            elif truncate and key in {"content", "message", "text"} and isinstance(v, str):
                sanitized[key] = v[:120]
            else:
                sanitized[key] = _sanitize_data(v, truncate=truncate or key in _TRUNCATE_SECTIONS)
        return sanitized

    if isinstance(data, str):
        data = _DB_MESSAGE_PATTERN.sub("[Filtered]", data)
        data = _SECRET_ARG_LIST_PATTERN.sub(r"\1'[Filtered]'", data)
        return _SECRET_ARG_PATTERN.sub(r"\1[Filtered]", data)

    if isinstance(data, list):
        return [_sanitize_data(item, truncate=truncate) for item in data]

    if isinstance(data, tuple):
        return tuple(_sanitize_data(item, truncate=truncate) for item in data)

    return data


def _resolve_release() -> str | None:
    try:
        return version("xingyubot")
    except PackageNotFoundError:
        return None


_CAPTURED_ATTR = "_xingyu_sentry_captured"
_AI_SDK_MECHANISMS = {"google_genai", "pydantic_ai"}


def _exception_of(hint: dict[str, Any]) -> BaseException | None:
    exc_info = hint.get("exc_info")
    if not exc_info:
        record = hint.get("log_record")
        exc_info = getattr(record, "exc_info", None) if record is not None else None
    return exc_info[1] if exc_info else None


def _already_captured(hint: dict[str, Any]) -> bool:
    exc = _exception_of(hint)
    return exc is not None and getattr(exc, _CAPTURED_ATTR, False)


def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    # 同一個例外已經由 capture_exception_safe 回報過，後續的 log.exception / 執行緒整合等重複事件直接丟棄
    if _already_captured(hint):
        return None
    # 任務在關機或重啟時被取消屬正常流程，apscheduler 會把 CancelledError 記成 error
    if isinstance(_exception_of(hint), asyncio.CancelledError):
        return None
    # py-cord 重連 gateway 時舊的 aiohttp 連線被 GC，asyncio 會記一筆 Unclosed connection，非本專案可處理
    if _is_unclosed_gateway_connection(event):
        return None
    if _is_transient_network_error(_exception_of(hint)):
        return None
    if _is_sdk_reported_model_unavailable(event, hint):
        return None
    # twitchAPI 聊天室重連失敗後會停止接收，由 TwitchBotThread 的 watchdog 重啟，不需另外回報
    if _is_twitch_chat_reconnect_failure(event):
        return None
    if is_ai_private(_exception_of(hint)):
        event = _rebuild_ai_event(event, hint)
    for value in (event.get("exception") or {}).get("values") or []:
        if str(value.get("module")).startswith(_DB_ERROR_MODULES):
            value["value"] = _REDACTED
    return _sanitize_data(event)


def _is_transient_network_error(exc: BaseException | None) -> bool:
    """連線層失敗（DNS、逾時、reset）或對方 5xx：定時任務下一輪會自動重試，只留本地 log。"""
    if exc is None:
        return False
    # 延遲 import：本模組在 main.py 最先載入，此時還不能觸發 starlib 的初始化
    from starlib.exceptions import APINetworkError

    if not isinstance(exc, APINetworkError):
        return False
    status = exc.status_code
    return status is None or status >= 500


def _is_sdk_reported_model_unavailable(event: dict[str, Any], hint: dict[str, Any]) -> bool:
    """sentry-sdk 的 AI 整合在每次請求失敗時就回報，早於我們的重試；重試後仍失敗由呼叫端以 capture_exception_safe 回報。"""
    exc = _exception_of(hint)
    # google-genai 的例外用 code，Pydantic AI 的用 status_code
    if 503 not in (getattr(exc, "code", None), getattr(exc, "status_code", None)):
        return False
    values = (event.get("exception") or {}).get("values") or []
    return any((value.get("mechanism") or {}).get("type") in _AI_SDK_MECHANISMS for value in values)


def _is_twitch_chat_reconnect_failure(event: dict[str, Any]) -> bool:
    if event.get("logger") != "twitchAPI.chat":
        return False
    message = (event.get("logentry") or {}).get("message") or ""
    return message.startswith("Connection to chat websocket lost")


def _is_unclosed_gateway_connection(event: dict[str, Any]) -> bool:
    if event.get("logger") != "asyncio":
        return False
    message = (event.get("logentry") or {}).get("formatted") or (event.get("logentry") or {}).get("message") or ""
    return message.startswith("Unclosed connection") and "gateway.discord.gg" in message


def sentry_options() -> dict[str, Any]:
    """決定哪些內容送出去的初始化設定；測試用同一份，只換掉傳送端。"""
    return {
        # 不收區域變數：request、scope 之類的物件 repr 帶 cookie 與 header 原文，變數名稱看不出來，逐一遮蔽會漏
        "include_local_variables": False,
        "before_send": before_send,
        "before_breadcrumb": before_breadcrumb,
        "before_send_transaction": before_send_transaction,
        "integrations": [
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
            AsyncioIntegration(),
            ThreadingIntegration(),
            SqlalchemyIntegration(),
        ],
    }


def init_sentry(service: str = "xingyubot") -> bool:
    global _SENTRY_INITIALIZED, config_error

    if _SENTRY_INITIALIZED:
        return True

    if sentry_sdk is None:
        return False

    sentry_enabled = _read_bool("SENTRY_ENABLED", False)
    sentry_dsn = _read_setting("SENTRY_DSN")
    if not sentry_enabled or not sentry_dsn:
        return False

    release = _read_setting("SENTRY_RELEASE") or _resolve_release()

    try:
        sentry_sdk.init(
            dsn=sentry_dsn,
            environment=_read_setting("SENTRY_ENVIRONMENT") or os.getenv("APP_ENV", "development"),
            release=release,
            debug=_read_bool("SENTRY_DEBUG", False),
            send_default_pii=_read_bool("SENTRY_SEND_DEFAULT_PII", False),
            traces_sample_rate=_read_float("SENTRY_TRACES_SAMPLE_RATE", 0.0),
            **sentry_options(),
        )
    except ValueError as exc:
        # DSN 格式錯誤
        config_error = f"SENTRY_DSN 無法使用：{exc}"
        return False

    sentry_sdk.set_tag("service", service)
    _SENTRY_INITIALIZED = True
    return True


def capture_exception_safe(
    exc: Exception, *, tags: dict[str, str] | None = None, extras: dict[str, Any] | None = None
) -> None:
    """帶 tags/extras 回報例外到 Sentry，每個例外只會回報一次。

    專案慣例：
    - 不需要 tags 時，直接 log.exception(...) / log.error(..., exc_info=e)，由 LoggingIntegration 回報。
    - 需要 tags 時呼叫本函式，之後本地 log 一律帶 exc_info（同一例外的後續事件會在 before_send 被丟棄）。
    - 不要用 log.error(f"...{e}") 記錄例外：沒有 exc_info 會變成另一筆無堆疊的訊息事件。
    """
    if sentry_sdk is None:
        return
    if getattr(exc, _CAPTURED_ATTR, False):
        return

    if tags or extras:
        with sentry_sdk.new_scope() as scope:
            for key, value in (tags or {}).items():
                scope.set_tag(key, value)
            for key, value in (extras or {}).items():
                if _is_sensitive_key(key):
                    scope.set_extra(key, "[Filtered]")
                else:
                    scope.set_extra(key, _sanitize_data(value, truncate=True))
            sentry_sdk.capture_exception(exc)
    else:
        sentry_sdk.capture_exception(exc)
    _mark_captured(exc)


def capture_message_safe(message: str, *, level: str = "info", tags: dict[str, str] | None = None) -> None:
    """回報沒有例外物件的事件（例如連線恢復）到 Sentry；沒裝 sentry-sdk 時不做事。"""
    if sentry_sdk is None:
        return

    with sentry_sdk.new_scope() as scope:
        for key, value in (tags or {}).items():
            scope.set_tag(key, value)
        sentry_sdk.capture_message(message, level=level)


def flush_safe(timeout: float = 2) -> None:
    """process 用 os._exit 結束前送出 Sentry 佇列；沒裝 sentry-sdk 時不做事。"""
    if sentry_sdk is None:
        return
    try:
        sentry_sdk.flush(timeout=timeout)
    except Exception:  # noqa: S110  process 即將結束，回報送不出去也不能擋住退出
        pass


def _mark_captured(exc: BaseException) -> None:
    _set_flag(exc, _CAPTURED_ATTR)


def _set_flag(exc: BaseException, name: str) -> None:
    try:
        setattr(exc, name, True)
    except AttributeError, TypeError:
        pass
