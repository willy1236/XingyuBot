"""執行期初始化驗收測試的共用工具：獨立的子資料庫、子 process、假 Sentry。

驗收對象的行為都發生在「一個新的 process」裡（import、啟動、結束），所以一律開子 process 觀察；
子 process 只靠環境變數指向子資料庫。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import Session, SQLModel, select

from starlib import sqldb
from starlib.database import AccessToken, APIType, Credential, CredentialType, OAuthClient
from starlib.database.postgresql.client import SQLRepository
from tests.helpers import seed, temp_db

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = Path(__file__).with_name("launcher.py")

BOT_CODE = 9
DISCORD_TOKEN = "discord-acceptance-token"
DB_KEYS = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")

#: AppSettings 資料庫以外的必填值；全部是假值，子 process 不必依賴本機 .env 檔
_SETTINGS = {
    "ZEROTIER_NETWORK_ID": "0000000000000000",
    "TASK_REPORT": "1",
    "FEEDBACK_CHANNEL": "2",
    "ERROR_REPORT": "3",
    "REPORT_CHANNEL": "4",
    "DM_CHANNEL": "5",
    "MENTIONED_CHANNEL": "6",
    "MENTION_EVERYONE_CHANNEL": "7",
    "VIP_ADMIN_CHANNEL": "8",
    "AUTH_SERVICE_KEY": "acceptance-key",
    # Discord 進入點必填；假 ID，不是任何真實帳號
    "OWNER_IDS": "[9100000000000501]",
    "AUTH_INTERNAL_URL": "http://127.0.0.1:9",
    # 不碰本機正在用的 Redis
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "API_WEBSITE": "false",
    "DEBUG_MODE": "true",
}


# ── 子資料庫 ──────────────────────────────────────────────


class ChildDB:
    def __init__(self, url: URL):
        self.url = url
        self.engine = create_engine(url, poolclass=NullPool)

    @property
    def name(self) -> str:
        return self.url.database

    @property
    def dsn(self) -> str:
        return self.url.render_as_string(hide_password=False)

    def env(self) -> dict[str, str]:
        return {
            "DB_HOST": self.url.host,
            "DB_PORT": str(self.url.port),
            "DB_USER": self.url.username,
            "DB_PASSWORD": self.url.password,
            "DB_NAME": self.url.database,
        }

    def add(self, *rows) -> None:
        with Session(self.engine) as session:
            session.add_all(rows)
            session.commit()

    def add_credential(self, source: APIType, seq: int, kind: CredentialType, make_row) -> None:
        with Session(self.engine) as session:
            credential = Credential(type=kind, source=source, source_seq=seq, client_name="acceptance")
            session.add(credential)
            session.flush()
            session.add(make_row(credential.id))
            session.commit()

    def delete_credential(self, source: APIType, seq: int, *token_models) -> None:
        """刪掉某組憑證底下的 token 列（Credential 本身一併刪除）。"""
        with Session(self.engine) as session:
            credential = session.exec(
                select(Credential).where(Credential.source == source, Credential.source_seq == seq)
            ).one()
            for model in token_models:
                for row in session.exec(select(model).where(model.credential_id == credential.id)).all():
                    session.delete(row)
            session.flush()
            session.delete(credential)
            session.commit()


def seed_complete(db: ChildDB) -> None:
    """一般測試憑證，加上 Discord bot token（seq = BOT_CODE）與 Twitch bot 應用程式（Twitch seq 2）。"""
    repo = SQLRepository(db.engine, scoped_session(sessionmaker(bind=db.engine, class_=Session)))
    schemas = {table.schema for table in SQLModel.metadata.tables.values() if table.schema}
    with db.engine.begin() as conn:
        for schema in schemas:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    SQLModel.metadata.create_all(db.engine)
    seed.prepare(repo)
    db.add_credential(
        APIType.Discord,
        BOT_CODE,
        CredentialType.Bearer_Token,
        lambda cid: AccessToken(credential_id=cid, access_token=DISCORD_TOKEN, expires_at=None),
    )
    db.add_credential(
        APIType.Twitch,
        2,
        CredentialType.Oauth2,
        lambda cid: OAuthClient(
            credential_id=cid,
            client_id="twitch-bot-id",
            client_secret="twitch-bot-secret",
            redirect_uri="https://api.example.test/oauth/twitch",
            callback_uri="https://api.example.test/eventsub",
            default_scopes=[],
        ),
    )


@contextmanager
def child_database(*, seeded: bool = True) -> Iterator[ChildDB]:
    """在本次測試的暫時資料庫旁另建一個；命名沿用 temp_db 的子資料庫規則，中斷時由 temp_db 清掉。"""
    parent = sqldb.engine.url
    temp_db.assert_test_database(parent.database)
    name = f"{parent.database}{temp_db.CHILD_INFIX}{secrets.token_hex(4)}"
    admin = create_engine(parent.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    db = ChildDB(parent.set(database=name))
    try:
        if seeded:
            seed_complete(db)
        yield db
    finally:
        db.engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# ── 子 process ──────────────────────────────────────────────


def child_env(db: ChildDB | None = None, **overrides: str | None) -> dict[str, str]:
    """`db=None` 代表環境與 env 檔都沒有資料庫設定。overrides 的值為 None 時移除該變數。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DB_", "SENTRY_", "DASHBOARD_")) and key != "BOT_CODE"
    }
    env.update(_SETTINGS)
    env.update(
        # 指到不存在的環境，讓 .env.<APP_ENV> 不被讀到
        APP_ENV="acceptance-none",
        BOT_CODE=str(BOT_CODE),
        SENTRY_ENABLED="false",
        SENTRY_DSN="",
        PYTHONPATH=str(ROOT),
        PYTHONUTF8="1",
        NO_PROXY="127.0.0.1,localhost",
    )
    if db is not None:
        env.update(db.env())
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    assert not (ROOT / ".env").exists(), "repo 根目錄有 .env 時，子 process 會讀到它的資料庫設定"
    return env


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


@dataclass
class Run:
    returncode: int
    output: str
    seconds: float

    def log_line(self, *patterns: str) -> str | None:
        """第一行同時符合所有 pattern 的訊息行；縮排行（traceback 的原始碼）不算。"""
        for line in self.output.splitlines():
            if line[:1].isspace():
                continue
            if all(re.search(p, line, re.IGNORECASE) for p in patterns):
                return line
        return None

    def tail(self) -> str:
        return f"returncode={self.returncode} seconds={self.seconds:.1f}\n{self.output[-5000:]}"


def run_python(args: list[str], env: dict[str, str], *, timeout: float = 90) -> Run:
    started = time.monotonic()
    try:
        done = subprocess.run(
            [sys.executable, *args],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        output = e.output.decode("utf-8", "replace") if isinstance(e.output, bytes) else (e.output or "")
        raise AssertionError(f"子 process 超過 {timeout} 秒沒有結束\n{_ANSI.sub('', output)[-5000:]}") from None
    return Run(done.returncode, _ANSI.sub("", done.stdout), time.monotonic() - started)


def launch(target: str, env: dict[str, str], *args: str, fake: str = "", timeout: float = 90) -> Run:
    """啟動進入點。target 是模組名（main、twitch_main）或 repo 內的腳本路徑；fake 是 launcher 的外部服務替身。"""
    return run_python([str(LAUNCHER), fake, target, *args], env, timeout=timeout)


_PRELUDE = """
import enum, sys

def entry(name):
    from starlib import runtime
    for obj in list(vars(runtime).values()):
        if isinstance(obj, type) and issubclass(obj, enum.Enum):
            if {"DISCORD", "TWITCH", "SCRIPT", "TEST"} <= set(obj.__members__):
                return obj[name]
    raise AssertionError("starlib.runtime 沒有含 DISCORD／TWITCH／SCRIPT／TEST 的進入點列舉")

def init(name, **kwargs):
    from starlib import runtime
    return runtime.init(entry(name), **kwargs)

def raises(exc_type, fn):
    try:
        fn()
    except exc_type as e:
        return e
    raise AssertionError(f"預期拋出 {exc_type}")

def block_network():
    import socket
    local = {"127.0.0.1", "::1", "localhost", None}
    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect

    def getaddrinfo(host, *a, **k):
        if host not in local:
            raise AssertionError(f"嘗試連外：{host}")
        return real_getaddrinfo(host, *a, **k)

    def connect(self, address):
        if isinstance(address, tuple) and address[0] not in local:
            raise AssertionError(f"嘗試連外：{address}")
        return real_connect(self, address)

    socket.getaddrinfo, socket.socket.connect = getaddrinfo, connect
"""


def snippet(code: str, env: dict[str, str], *, timeout: float = 90) -> Run:
    """在乾淨的 process 執行一段程式；斷言寫在程式裡，失敗時把子 process 的輸出帶進斷言訊息。"""
    run = run_python(["-c", _PRELUDE + textwrap.dedent(code)], env, timeout=timeout)
    assert run.returncode == 0, run.tail()
    return run


# ── 假 Sentry ──────────────────────────────────────────────


class FakeSentry:
    def __init__(self):
        self.events: list[dict] = []
        events = self.events

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                encoding = self.headers.get("Content-Encoding")
                if encoding == "gzip":
                    body = gzip.decompress(body)
                elif encoding == "br":
                    import brotli

                    body = brotli.decompress(body)
                events.extend(_events_in(body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self) -> dict[str, str]:
        return {"SENTRY_ENABLED": "true", "SENTRY_DSN": f"http://public@127.0.0.1:{self.server.server_port}/1"}

    def texts(self) -> list[str]:
        """每個事件的訊息、例外與附加資料；不含 stacktrace，原始碼裡的字不算數。"""
        result = []
        for event in self.events:
            logentry = event.get("logentry") or {}
            parts = [event.get("message"), logentry.get("formatted"), logentry.get("message")]
            for exc in (event.get("exception") or {}).get("values", []):
                parts += [exc.get("type"), exc.get("value")]
            parts += [json.dumps(event.get(key), ensure_ascii=False) for key in ("tags", "extra") if event.get(key)]
            result.append(" | ".join(str(p) for p in parts if p))
        return result

    def has(self, *patterns: str) -> bool:
        return any(all(re.search(p, t, re.IGNORECASE | re.DOTALL) for p in patterns) for t in self.texts())


def _events_in(envelope: bytes) -> list[dict]:
    events = []
    position = envelope.find(b"\n") + 1
    while 0 < position < len(envelope):
        end = envelope.find(b"\n", position)
        if end < 0:
            break
        header = json.loads(envelope[position:end])
        position = end + 1
        if "length" in header:
            payload = envelope[position : position + header["length"]]
            position += header["length"] + 1
        else:
            end = envelope.find(b"\n", position)
            end = len(envelope) if end < 0 else end
            payload = envelope[position:end]
            position = end + 1
        if header.get("type") == "event":
            events.append(json.loads(payload))
    return events


@contextmanager
def fake_sentry() -> Iterator[FakeSentry]:
    sentry = FakeSentry()
    try:
        yield sentry
    finally:
        sentry.server.shutdown()
        sentry.server.server_close()


# ── 網路替身 ──────────────────────────────────────────────


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def silent_server() -> Iterator[int]:
    """接受 TCP 連線但永遠不回應，模擬卡住的資料庫。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(64)
        yield s.getsockname()[1]


@contextmanager
def late_proxy(host: str, port: int, delay: float) -> Iterator[int]:
    """delay 秒之後才開始接受連線並轉送到真正的資料庫，模擬開機時資料庫比 bot 晚就緒。"""
    listen_port = closed_port()
    sockets: list[socket.socket] = []

    def pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                s.close()

    def serve() -> None:
        time.sleep(delay)
        server = socket.socket()
        sockets.append(server)
        server.bind(("127.0.0.1", listen_port))
        server.listen(16)
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            upstream = socket.create_connection((host, port))
            sockets.extend((client, upstream))
            for pair in ((client, upstream), (upstream, client)):
                threading.Thread(target=pipe, args=pair, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield listen_port
    finally:
        for s in sockets:
            s.close()
