"""在子 process 以 `__main__` 啟動進入點：`launcher.py <fake> <模組名或腳本路徑> [參數...]`。

只替換第三方套件（py-cord、twitchAPI）對外連線的那一層，產品程式碼照原樣執行。
替身以逗號分隔；空字串代表完全不替換。除非 fake 含 `online`，一律擋掉本機以外的連線。
環境變數 `LAUNCHER_DB_DEADLINE`、`LAUNCHER_DB_RETRY_INTERVAL` 縮短 `starlib.runtime` 的資料庫重試截止時間與間隔，
此時重試階段結束後會印出 `MARKER database-retry`：階段開始、結束與每次嘗試當下 process 已啟動的秒數。
"""

from __future__ import annotations

import json
import os
import runpy
import socket
import sys
import time

LOCAL = {"127.0.0.1", "::1", "localhost", None}


def _report(marker: str, **data) -> None:
    """印出走到哪一步後立刻結束，不讓進入點繼續往下連外部服務。"""
    print(f"\nMARKER {marker} {json.dumps(data, ensure_ascii=False, default=str)}", flush=True)
    os._exit(0)


def block_network() -> None:
    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect

    def getaddrinfo(host, *args, **kwargs):
        if host not in LOCAL:
            raise OSError(f"測試擋下對外連線：{host}")
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(self, address):
        if isinstance(address, tuple) and address[0] not in LOCAL:
            raise OSError(f"測試擋下對外連線：{address}")
        return real_connect(self, address)

    socket.getaddrinfo, socket.socket.connect = getaddrinfo, connect


def discord_login_rejected() -> None:
    import discord

    async def static_login(self, token):
        raise discord.LoginFailure("Improper token has been passed.")

    discord.http.HTTPClient.static_login = static_login


def discord_ready_to_login() -> None:
    import discord

    async def start(self, token, *args, **kwargs):
        runtime = getattr(self, "runtime", None)
        _report(
            "discord-login",
            token=token,
            cogs=sorted(self.cogs),
            runtime_db=type(getattr(runtime, "db", None)).__name__,
        )

    discord.Client.start = start


def twitch_app_rejected() -> None:
    from twitchAPI.twitch import Twitch
    from twitchAPI.type import TwitchAuthorizationException

    async def generate(self):
        raise TwitchAuthorizationException("Authentication failed with code 403 (invalid client secret)")

    Twitch._generate_app_token = generate


def twitch_app_accepted() -> None:
    from twitchAPI.oauth import UserAuthenticator
    from twitchAPI.twitch import Twitch

    async def generate(self):
        self._app_auth_token = "fake-app-token"
        self._has_app_auth = True

    async def authenticate(self, *args, **kwargs):
        from starServer.twitch_bot import state

        runtime = getattr(state, "runtime", None)
        _report("twitch-reauthorize", runtime_db=type(getattr(runtime, "db", None)).__name__)

    Twitch._generate_app_token = generate
    UserAuthenticator.authenticate = authenticate


FAKES = {
    "discord-rejected": discord_login_rejected,
    "discord-login": discord_ready_to_login,
    "twitch-rejected": twitch_app_rejected,
    "twitch-reauthorize": twitch_app_accepted,
}


def shorten_database_wait() -> None:
    """測資料庫等待的測試用環境變數縮短截止時間與重試間隔（秒）；不設就是產品的真實值。"""
    deadline, interval = os.environ.get("LAUNCHER_DB_DEADLINE"), os.environ.get("LAUNCHER_DB_RETRY_INTERVAL")
    if deadline is None and interval is None:
        return
    from starlib import runtime

    if deadline is not None:
        runtime._DB_DEADLINE = float(deadline)
    if interval is not None:
        runtime._DB_RETRY_INTERVAL = float(interval)
    record_database_retry(runtime)


def record_database_retry(runtime) -> None:
    """時間一律從 process 啟動起算，和產品的期限同一個基準，測試才不必猜啟動花了多久。"""
    real_connect = runtime._connect_database

    def connect_database(url, entry):
        import psutil

        from starlib.database.postgresql import client

        created = psutil.Process().create_time()
        real_create, attempts = client.create_sqldb, []

        def age() -> float:
            return time.time() - created

        def create_sqldb(*args, **kwargs):
            attempt = {"begin": age()}
            attempts.append(attempt)
            try:
                return real_create(*args, **kwargs)
            finally:
                attempt["end"] = age()

        started = age()
        client.create_sqldb = create_sqldb
        try:
            return real_connect(url, entry)
        finally:
            client.create_sqldb = real_create
            data = {"started": started, "ended": age(), "attempts": attempts}
            print(f"\nMARKER database-retry {json.dumps(data)}", flush=True)

    runtime._connect_database = connect_database


def main() -> None:
    fake, target, *args = sys.argv[1:]
    names = [n for n in fake.split(",") if n]
    root = os.getcwd()
    sys.path[0] = root

    if "online" not in names:
        block_network()
    if any(n in FAKES for n in names):
        # 進入點的 asyncio 修正要在 import py-cord／twitchAPI 之前生效
        import asyncio
        import inspect

        asyncio.iscoroutinefunction = inspect.iscoroutinefunction
    for name in names:
        if name in FAKES:
            FAKES[name]()
    shorten_database_wait()

    sys.argv = [target, *args]
    if target.endswith(".py"):
        runpy.run_path(os.path.join(root, target), run_name="__main__")
    else:
        runpy.run_module(target, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
