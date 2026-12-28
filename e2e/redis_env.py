"""E2E 的 Redis 只讀取專用設定，並在啟動產品之前清空該測試資料庫。"""

import os
from urllib.parse import urlsplit, urlunsplit

from redis import Redis, RedisError

from e2e.args import StartupError


def isolated_redis_url(url: str) -> str:
    """子行程情境用下一個 db：同一個 db 裡，主行程的 bot 會和它搶同一個 consumer group 的事件。"""
    parts = urlsplit(url)
    path = parts.path.strip("/")
    db = int(path) if path.isdigit() else 0
    return urlunsplit(parts._replace(path=f"/{(db + 1) % 16}"))


def prepare_redis() -> Redis | None:
    os.environ["REDIS_URL"] = ""
    url = os.environ.get("E2E_REDIS_URL", "").strip()
    if not url:
        return None
    try:
        endpoint = urlsplit(url)
        port = endpoint.port
    except ValueError:
        raise StartupError("Redis", "E2E_REDIS_URL 格式不正確") from None
    if (
        endpoint.scheme not in {"redis", "rediss"}
        or endpoint.hostname != "127.0.0.1"
        or port in {None, 0, 6379}
        or endpoint.query
        or endpoint.fragment
    ):
        raise StartupError("Redis", "E2E_REDIS_URL 必須指向 127.0.0.1 的專用埠，禁止 6379 與 URL 選項")
    try:
        client = Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2, decode_responses=True)
        try:
            client.flushdb()
        except RedisError:
            client.close()
            raise
    except ValueError, RedisError:
        raise StartupError("Redis", f"無法清空 127.0.0.1:{port} 的測試資料庫") from None
    os.environ["REDIS_URL"] = url
    return client
