"""連線目標的寫入守衛：本機與正式機的庫名相同，只有名稱含 `_test` 的庫能不經確認寫入。"""

from __future__ import annotations

from sqlalchemy.engine import URL

CONFIRM_FLAG = "--yes-this-database"


class UnsafeDatabase(RuntimeError):
    pass


def settings_url() -> URL:
    from starlib.settings import get_settings

    s = get_settings()
    missing = [k for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME") if getattr(s, k) is None]
    if missing:
        raise UnsafeDatabase(f"資料庫設定缺少 {', '.join(missing)}")
    return URL.create("postgresql+psycopg", s.DB_USER, s.DB_PASSWORD, s.DB_HOST, s.DB_PORT, s.DB_NAME)


def describe(url: URL) -> str:
    return f"{url.host}:{url.port} / {url.database}"


def check_writable(url: URL, *, confirmed: bool) -> None:
    if confirmed or "_test" in (url.database or ""):
        return
    raise UnsafeDatabase(f"目標庫 {describe(url)} 的名稱不含 _test；確認要寫入這個庫時加 {CONFIRM_FLAG}")
