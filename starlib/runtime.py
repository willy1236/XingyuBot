"""各進入點明確初始化的入口。import 任何模組都不連資料庫、不讀憑證、不建外部 client，全部延到 `init()` 之後。

模組層級的全域名稱（`sqldb`、`starlib.instance` 的 client 等）一律用 `lazy()` 建成代理，不寫 module-level
`__getattr__`：`from x import name` 在 import 時就會觸發它。

本模組頂層只 import 標準函式庫：`starlib.database` 與 `starlib.instance` 反過來 import 本模組。
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, Never

if TYPE_CHECKING:
    import tweepy
    from sqlalchemy.engine import URL

    from .database import APIType
    from .database.postgresql.client import SQLRepository
    from .providers import *
    from .settings import AppSettings

__all__ = [
    "Entry",
    "NotInitializedError",
    "Runtime",
    "StartupError",
    "abort",
    "database_proxy",
    "init",
    "is_configured",
    "is_initialized",
    "lazy",
]

log = logging.getLogger(__name__)

_DB_COMPONENT = "資料庫"
_DB_SETTINGS = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")
# 重試以截止時間為準：下一次嘗試要在「已經過時間＋單次嘗試上限」仍不超過截止時間時才開始。
# 從 process 啟動起算，最後一次嘗試的結束時間落在 (截止時間 - 嘗試上限 - 間隔) 到截止時間之間，
# 加上結束前的 Sentry flush，整體約 30 到 40 秒，位於要求的 25 到 45 秒中段
_DB_DEADLINE = 36
_DB_RETRY_INTERVAL = 3


class Entry(Enum):
    DISCORD = "discord"
    """Discord bot，包含同一個 process 裡的 web。"""
    TWITCH = "twitch"
    SCRIPT = "script"
    TEST = "test"
    """測試與 e2e。"""


#: 各進入點可取用的外部 client；None 代表全部
_CLIENTS: dict[Entry, frozenset[str] | None] = {
    Entry.DISCORD: None,
    Entry.TWITCH: frozenset({"tw_api"}),
    Entry.SCRIPT: frozenset(),
    Entry.TEST: None,
}


class NotInitializedError(RuntimeError):
    def __init__(self, component: str, entry: Entry | None = None):
        self.component = component
        reason = f"（進入點 {entry.name} 不提供）" if entry else ""
        super().__init__(f"{component} 尚未初始化{reason}")


class StartupError(RuntimeError):
    """必須元件缺少或失敗。"""


class _State:
    def __init__(self):
        self.entry: Entry | None = None
        self.objects: dict[str, Any] = {}
        self.factories: dict[str, Callable[[], Any]] = {}
        # 建立物件時會取用其他代理（例如建 client 要讀 sqldb），需可重入
        self.lock = threading.RLock()
        #: 初始化時查過的結果，之後不重查
        self.configured: frozenset[tuple[int, int]] | None = None

    def resolve(self, name: str) -> Any:
        entry = self.entry
        if entry is None:
            raise NotInitializedError(name)
        allowed = _CLIENTS[entry]
        if name != _DB_COMPONENT and allowed is not None and name not in allowed:
            raise NotInitializedError(name, entry)
        try:
            return self.objects[name]
        except KeyError:
            pass
        with self.lock:
            if name not in self.objects:
                self.objects[name] = self.factories[name]()
            return self.objects[name]


_state = _State()


class _Proxy:
    __slots__ = ("_name",)

    def __init__(self, name: str):
        object.__setattr__(self, "_name", name)

    def __getattr__(self, attr: str) -> Any:
        return getattr(_state.resolve(self._name), attr)

    def __setattr__(self, attr: str, value: Any) -> None:
        setattr(_state.resolve(self._name), attr, value)

    def __delattr__(self, attr: str) -> None:
        delattr(_state.resolve(self._name), attr)

    # `SQLRepository` 支援 `sqldb[key]`，型別宣告為它的代理也要能用
    def __getitem__(self, key: Any) -> Any:
        return _state.resolve(self._name)[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        _state.resolve(self._name)[key] = value

    def __repr__(self) -> str:
        return f"<lazy {self._name}>"


def database_proxy() -> SQLRepository:
    """全域 `sqldb` 的代理；真正的物件由 `init()` 放入。"""
    return _Proxy(_DB_COMPONENT)  # pyright: ignore[reportReturnType]


def lazy[T](name: str, factory: Callable[[], T]) -> T:
    """回傳代理：初始化後第一次取用屬性時呼叫 `factory`，之後一直沿用同一個物件。

    轉送屬性的讀取、設定、刪除與 `[]` 的讀取、設定；其他特殊方法（`len`、呼叫、`with`、迭代）與 `isinstance` 不轉送。
    """
    _state.factories[name] = factory
    return _Proxy(name)  # pyright: ignore[reportReturnType]


class Runtime:
    """`init()` 的結果。屬性與同名的全域代理指向同一組物件。"""

    if TYPE_CHECKING:
        mcss_api: McssAPI
        mcsm_api: McsManagerAPI
        yt_rss: YoutubeRSS
        google_api: GoogleAPI
        yt_push: YoutubePush
        tw_api: TwitchAPI
        twitter_api: tweepy.Client
        rss_hub: RssHub
        cwa_api: CWA_API
        apexapi: ApexAPI
        cli_api: CLIInterface
        ncdr_rss: NCDRRSS
        riot_api: RiotAPI

    @property
    def db(self) -> SQLRepository:
        return _state.resolve(_DB_COMPONENT)

    def is_configured(self, api_type: APIType, seq: int = 1) -> bool:
        return is_configured(api_type, seq)

    def __getattr__(self, name: str) -> Any:
        if name not in _state.factories:
            raise AttributeError(name)
        return _state.resolve(name)


def is_initialized() -> bool:
    return _state.entry is not None


def is_configured(api_type: APIType, seq: int = 1) -> bool:
    """初始化後查詢某組憑證是否齊全，只看初始化時的結果。初始化前拋 `NotInitializedError`；沒登記在對照表的拋 `ValueError`。"""
    from .database.postgresql.credential_map import CREDENTIAL_MAP

    configured = _state.configured
    if configured is None:
        raise NotInitializedError("憑證設定")
    key = (int(api_type), seq)
    if not any((int(c.api_type), c.seq) == key for c in CREDENTIAL_MAP):
        raise ValueError(f"{api_type.name} seq {seq} 沒有登記在憑證對照表")
    return key in configured


def init(
    entry: Entry,
    *,
    database_url: str | None = None,
    prepare_db: Callable[[SQLRepository], None] | None = None,
) -> Runtime:
    """進入點啟動時呼叫一次。必須元件缺少或失敗時以 exit code 1 結束 process。

    `database_url` 與 `prepare_db`（建表之後、檢查憑證之前執行）只給測試與 e2e 用。
    """
    if _state.entry is not None:
        raise RuntimeError(f"runtime 已經初始化過（{_state.entry.name}），同一個 process 只能初始化一次")

    try:
        _check_sentry_config()
        _load_settings()
        # 清單與戶籍是 instance 的容器，client 的 factory 也在那裡登記
        from . import instance

        db = _connect_database(database_url or _database_url_from_settings(entry), entry)
        _check_schema_version(db)
        if prepare_db is not None:
            prepare_db(db)
        _check_required_credentials(entry, db)
        _state.configured = _load_configured(entry, db)
        instance.load_database_lists(db)
        if entry in (Entry.DISCORD, Entry.TEST):
            _load_guild_features(entry, db)
        db.release_session()
    except StartupError as exc:
        _state.configured = None
        abort(str(exc), exc.__cause__)
    except Exception as exc:
        _state.configured = None
        abort(f"啟動失敗：{type(exc).__name__}: {exc}", exc)

    _state.objects[_DB_COMPONENT] = db
    _state.entry = entry
    return Runtime()


def abort(message: str, exc: BaseException | None = None) -> Never:
    """必須元件失敗：寫 log、送 Sentry、以 exit code 1 結束。"""
    from sentry_bootstrap import capture_exception_safe, flush_safe, init_sentry

    # 腳本沒有呼叫 bootstrap.setup_runtime()
    init_sentry(service="script")
    error = StartupError(message)
    error.__cause__ = exc
    capture_exception_safe(error, tags={"source": "startup"})
    # 掛上同一個例外，LoggingIntegration 的重複事件才會被丟棄
    log.error(message, exc_info=error)
    flush_safe(2)
    sys.exit(1)


def _check_sentry_config() -> None:
    import sentry_bootstrap

    if sentry_bootstrap.config_error:
        raise StartupError(f"設定格式錯誤：{sentry_bootstrap.config_error}")


def _load_settings() -> AppSettings:
    """設定格式錯誤與缺欄位走同一個啟動錯誤出口。"""
    from .settings import get_settings

    try:
        return get_settings()
    except RuntimeError as exc:
        raise StartupError(f"設定格式錯誤：{' '.join(str(exc).split())}") from exc


def _database_url_from_settings(entry: Entry) -> URL:
    from sqlalchemy.engine import URL

    settings: AppSettings = _load_settings()
    required = (*_DB_SETTINGS, "BOT_CODE", "OWNER_IDS") if entry is Entry.DISCORD else _DB_SETTINGS
    missing = [name for name in required if getattr(settings, name) in (None, "", [])]
    if missing:
        raise StartupError(f"缺少設定：{', '.join(missing)}（環境變數與 env 檔都沒有）")
    return URL.create(
        drivername="postgresql+psycopg",
        username=settings.DB_USER,
        password=settings.DB_PASSWORD,
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        database=settings.DB_NAME,
    )


def _startup_age(entry: Entry) -> float:
    """init() 被呼叫時，process 已經啟動了多久。測試的 process 不是為了這次初始化而啟動，不算。"""
    if entry is Entry.TEST:
        return 0
    import psutil

    return max(0.0, time.time() - psutil.Process().create_time())


def _attempt_limit(url: URL) -> float:
    """單次連線嘗試的時間上限：psycopg 的 connect_timeout 對主機名稱解析出的每個位址各算一次。"""
    import socket

    from .database.postgresql.client import CONNECT_TIMEOUT

    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(url.host, url.port, type=socket.SOCK_STREAM)}
    except OSError, UnicodeError:
        addresses = set()
    return CONNECT_TIMEOUT * max(1, len(addresses))


def _connect_database(url: str | URL, entry: Entry) -> SQLRepository:
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError

    from .database.postgresql.client import create_sqldb

    url = make_url(url)
    limit = _attempt_limit(url)
    origin = time.monotonic() - _startup_age(entry)
    while True:
        try:
            return create_sqldb(url)
        except OperationalError as exc:
            if time.monotonic() - origin + _DB_RETRY_INTERVAL + limit > _DB_DEADLINE:
                raise StartupError(f"資料庫連線失敗：{str(exc.orig).strip().splitlines()[0]}") from exc
            log.warning("資料庫連線失敗，%d 秒後重試", _DB_RETRY_INTERVAL)
            time.sleep(_DB_RETRY_INTERVAL)


def _check_schema_version(db: SQLRepository) -> None:
    """正式環境只檢查資料庫版本，升版由維護者先跑 `scripts/db_migrate.py upgrade`；非正式環境的表由 create_all 建，沒有版本。"""
    from sqlalchemy import text

    from .settings import is_production

    if not is_production():
        return

    import migrations
    from migrations.models import METADATA

    with db.engine.connect() as conn:
        if conn.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar_one():
            versions = set(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())
        else:
            versions = set()
        tables = {f"{t.schema}.{t.name}" for md in METADATA for t in md.tables.values()}
        has_tables = not tables.isdisjoint(
            conn.execute(text("SELECT schemaname || '.' || tablename FROM pg_tables")).scalars()
        )

    head = migrations.head_revision()
    if not versions:
        if has_tables:
            raise StartupError(
                "資料庫已有資料表但沒有版本紀錄，請先執行 `scripts/db_migrate.py stamp-baseline` 標記起點"
            )
        raise StartupError("資料庫是空的，請先執行 `scripts/db_migrate.py upgrade` 建立資料表")
    if versions == {head}:
        return
    if versions <= migrations.known_revisions():
        raise StartupError(
            f"資料庫版本 {'、'.join(sorted(versions))} 落後程式的 {head}，請先執行 `scripts/db_migrate.py upgrade`"
        )
    log.warning(
        "資料庫 revision %s 程式不認得（程式的 head 是 %s），可能是較新的版本升過後回退；照常啟動",
        "、".join(sorted(versions - migrations.known_revisions())),
        head,
    )


def _check_required_credentials(entry: Entry, db: SQLRepository) -> None:
    from .database import APIType
    from .exceptions import FeatureNotConfiguredError
    from .settings import get_settings

    if entry is Entry.DISCORD:
        bot_code = get_settings().BOT_CODE
        if not bot_code or not bot_code.isdigit():
            raise StartupError(f"BOT_CODE 必須是數字，目前是 {bot_code!r}")
        try:
            token = db.get_access_token(APIType.Discord, int(bot_code)).access_token
        except FeatureNotConfiguredError:
            token = None
        if not token:
            raise StartupError(f"缺少 Discord bot token（資料庫憑證 Discord seq {bot_code}）")
    elif entry is Entry.TWITCH:
        try:
            client = db.get_oauth_client(APIType.Twitch, 2)
        except FeatureNotConfiguredError:
            client = None
        if not client or not client.client_id or not client.client_secret:
            raise StartupError("缺少 Twitch bot 應用程式的 client ID 或 client secret（資料庫憑證 Twitch seq 2）")


def _load_configured(entry: Entry, db: SQLRepository) -> frozenset[tuple[int, int]]:
    """逐項讀對照表的憑證；DISCORD、TWITCH 把缺少的寫成一行 warning，不送 Sentry。"""
    from .database.postgresql.credential_map import CREDENTIAL_MAP
    from .exceptions import FeatureNotConfiguredError

    configured: set[tuple[int, int]] = set()
    missing = []
    for credential in CREDENTIAL_MAP:
        try:
            for reader in credential.readers:
                getattr(db, reader)(credential.api_type, credential.seq)
        except FeatureNotConfiguredError:
            missing.append(credential)
        else:
            configured.add((int(credential.api_type), credential.seq))
    if entry is Entry.TWITCH:
        missing = [c for c in missing if c.twitch_bot]
    if missing and entry in (Entry.DISCORD, Entry.TWITCH):
        log.warning("缺少憑證，以下功能已關閉：%s", "；".join(f"{c.name}（{c.features}）" for c in missing))
    return frozenset(configured)


def _load_guild_features(entry: Entry, db: SQLRepository) -> None:
    """設定表建好但還沒寫入設定列時，所有社群功能靜默關閉，所以把啟用清單寫進 log 讓維護者看得出來。"""
    from . import guild_features

    guild_features.load(db)
    if entry is Entry.DISCORD:
        log.info(guild_features.describe())


def _reset() -> None:
    """清掉初始化狀態，只給測試在同一個 process 以另一個資料庫重新初始化用。"""
    with _state.lock:
        db = _state.objects.get(_DB_COMPONENT)
        if db is not None:
            db.shutdown()
        _state.objects.clear()
        _state.configured = None
        _state.entry = None
