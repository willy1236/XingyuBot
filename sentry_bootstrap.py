import asyncio
import logging
import os
import re
import traceback
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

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

# 只截斷使用者附加資料中的長文字（如 Discord 訊息內容），不動事件本身的錯誤訊息與 breadcrumbs
_TRUNCATE_SECTIONS = {"extra"}

_SENTRY_INITIALIZED = False
#: Sentry 設定無法使用的原因，由 runtime.init() 當成啟動錯誤回報
config_error: str | None = None


# 這些模組的堆疊裡有對話原文、成員記憶、相處方式與 prompt：區域變數、例外訊息（SQL 參數、供應商錯誤本文）都不能帶出
_PRIVATE_MODULES = (
    "starlib.ai_chat",
    "starDiscord.ai_chat",
    "starDiscord.cmds.ai_chat",
    "starDiscord.cmds.memory",
    "starServer.dashboard.ops_ai",
    "pydantic_ai",
    "google.genai",
)
_REDACTED = "[Filtered]"


def _is_private_module(name: str | None) -> bool:
    return name is not None and name.startswith(_PRIVATE_MODULES)


def format_private_exception(exc: BaseException) -> str | None:
    """經過上述模組的例外改成只有呼叫位置與類別的文字（含例外鏈）；與它們無關時回 None。給本機 log 用。"""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    if not any(
        _is_private_module(f.f_globals.get("__name__")) for e in chain for f, _ in traceback.walk_tb(e.__traceback__)
    ):
        return None
    parts = [
        "".join(["Traceback (most recent call last):\n", *traceback.extract_tb(e.__traceback__).format()])
        + f"{type(e).__module__}.{type(e).__qualname__}: {_REDACTED}"
        for e in reversed(chain)
    ]
    return "\n\n".join(parts)


def _redact_private(event: dict[str, Any]) -> None:
    """事件經過上述模組時，拿掉所有堆疊的區域變數與例外訊息。就地修改。"""
    exceptions = (event.get("exception") or {}).get("values") or []
    threads = (event.get("threads") or {}).get("values") or []
    stacks = [item.get("stacktrace") or {} for item in (*exceptions, *threads)]
    stacks.append(event.get("stacktrace") or {})
    frames = [frame for stack in stacks for frame in stack.get("frames") or []]
    private = (
        _is_private_module(event.get("logger"))
        or any(_is_private_module(frame.get("module")) for frame in frames)
        or any((e.get("mechanism") or {}).get("type") in _AI_SDK_MECHANISMS for e in exceptions)
    )
    if not private:
        return
    for frame in frames:
        frame.pop("vars", None)
    for item in exceptions:
        item["value"] = _REDACTED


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
    _redact_private(event)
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
            before_send=before_send,
            integrations=[
                LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
                AsyncioIntegration(),
                ThreadingIntegration(),
                SqlalchemyIntegration(),
            ],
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
    except Exception:
        pass


def _mark_captured(exc: BaseException) -> None:
    try:
        setattr(exc, _CAPTURED_ATTR, True)
    except AttributeError, TypeError:
        pass
