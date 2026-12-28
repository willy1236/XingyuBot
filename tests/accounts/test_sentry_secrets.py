"""送往 Sentry 的內容不含 cookie、sid、事件 token（假 auth server、假 bot，真實 PostgreSQL，只換掉 Sentry 傳送端）。

兩層保護分開驗：`sentry` 照正式設定；`inner_only` 拿掉 sentry_bootstrap 的統一處理（收區域變數、不遮資料庫訊息），
驗登入與事件端點自己的遮蔽不依賴它。
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from uuid import uuid4

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport
from sqlalchemy import delete, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

import sentry_bootstrap
from starlib import sqldb
from starlib.database import RevokedOidcSid
from starlib.settings import get_settings
from starServer.dashboard import domalyze_login
from tests.accounts.oidc_helpers import (  # noqa: F401  server 是 fixture
    EVENT_TOKEN,
    callback,
    deliver,
    link,
    login,
    new_client,
    revocation,
    select_discord,
    server,
    session_rows,
)


@pytest.fixture(autouse=True)
def _no_revocations():
    yield
    with Session(sqldb.engine) as s:
        s.exec(delete(RevokedOidcSid))
        s.commit()


class Collect(Transport):
    def __init__(self):
        super().__init__()
        self.items: list[str] = []

    def capture_envelope(self, envelope) -> None:
        self.items.extend(item.get_bytes().decode() for item in envelope.items)

    def dumped(self) -> str:
        sentry_sdk.flush()
        return "\n".join(self.items)


@contextmanager
def sentry_client(**overrides):
    transport = Collect()
    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    scope.set_client(
        sentry_sdk.Client(
            dsn="https://public@sentry.invalid/1",
            transport=transport,
            traces_sample_rate=1.0,
            **(sentry_bootstrap.sentry_options() | overrides),
        )
    )
    try:
        with sentry_sdk.isolation_scope() as isolated:
            isolated.clear_breadcrumbs()
            yield transport
    finally:
        scope.set_client(previous)


@pytest.fixture
def sentry(request):
    with sentry_client(send_default_pii=getattr(request, "param", False)) as transport:
        yield transport


@pytest.fixture
def inner_only(monkeypatch):
    monkeypatch.setattr(sentry_bootstrap, "_DB_ERROR_MODULES", ())
    monkeypatch.setattr(sentry_bootstrap, "_DB_MESSAGE_PATTERN", re.compile(r"(?!)"))
    with sentry_client(include_local_variables=True) as transport:
        yield transport


def assert_reported_without(transport: Collect, **secrets: str) -> None:
    dumped = transport.dumped()
    # 先算成清單與布林值：pytest 對幾十萬字的內容做差異比對要跑好幾分鐘
    reported = '"exception"' in dumped or '"logentry"' in dumped
    leaked = [name for name, value in secrets.items() if value in dumped]
    assert reported, "要有回報，下面的比對才有意義"
    assert not leaked, f"送進了 Sentry：{leaked}"


@contextmanager
def table_unavailable(table: str):
    """讓這張表的查詢得到真的資料庫錯誤，訊息帶 SQL 與參數。"""
    sqldb.release_session()
    with sqldb.engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE credentials.{table} RENAME TO {table}_gone"))
    try:
        yield
    finally:
        sqldb.release_session()
        with sqldb.engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE credentials.{table}_gone RENAME TO {table}"))


@contextmanager
def session_inserts_fail():
    """資料庫拒絕寫入 session，錯誤訊息帶著 sid。"""
    with sqldb.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE FUNCTION credentials.fail_session_insert() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'rejected sid %', NEW.oidc_sid; END $$"
            )
        )
        conn.execute(
            text(
                "CREATE TRIGGER fail_session_insert BEFORE INSERT ON credentials.dashboard_session "
                "FOR EACH ROW EXECUTE FUNCTION credentials.fail_session_insert()"
            )
        )
    try:
        yield
    finally:
        with sqldb.engine.begin() as conn:
            conn.execute(text("DROP TRIGGER fail_session_insert ON credentials.dashboard_session"))
            conn.execute(text("DROP FUNCTION credentials.fail_session_insert()"))


def quietly(send):
    """TestClient 可能把沒被處理的例外拋回來；這裡只看 Sentry 收到什麼。"""
    try:
        return send()
    except Exception:
        return None


def picker(server):
    link(server, "multi")
    client = new_client()
    callback(client, server)
    return client, client.cookies["dashboard_pick"]


PII = pytest.mark.parametrize("sentry", [False, True], ids=["no-pii", "pii"], indirect=True)


# ====== 照正式設定：cookie ======
@PII
@pytest.mark.parametrize("endpoint", ["candidates", "select"])
def test_pick_cookie_stays_out_of_sentry_when_the_database_fails(server, sentry, endpoint):
    client, pick = picker(server)

    with table_unavailable("revoked_oidc_sid"):
        quietly(
            lambda: client.get("/dashboard/login/candidates") if endpoint == "candidates" else select_discord(client)
        )

    assert_reported_without(sentry, dashboard_pick=pick, sid=server.sid)


@PII
def test_session_cookie_stays_out_of_sentry_when_the_database_fails(server, sentry):
    client, sid = login(server)
    cookie = client.cookies["dashboard_session"]
    sentry.items.clear()

    with table_unavailable("dashboard_session"):
        quietly(lambda: client.get("/dashboard/me"))

    assert_reported_without(sentry, dashboard_session=cookie, sid=sid)


@PII
def test_oidc_cookie_stays_out_of_sentry_when_the_database_fails(server, sentry, monkeypatch):
    link(server)
    client = new_client()
    cookies = []
    handle = domalyze_login._handle_callback

    async def record_cookie(request, cookie):
        cookies.append(request.cookies["dashboard_oidc"])
        return await handle(request, cookie)

    monkeypatch.setattr(domalyze_login, "_handle_callback", record_cookie)

    with table_unavailable("dashboard_session"):
        quietly(lambda: callback(client, server))

    assert_reported_without(sentry, dashboard_oidc=cookies[0], sid=server.sid)


@pytest.mark.parametrize("style", ["argument", "f-string"])
def test_database_error_logged_as_text_stays_out_of_later_events(server, sentry, style):
    """例外訊息寫進 log 時，這筆事件與之後事件的 breadcrumb 都不帶 SQL 參數與資料庫回報的值。"""
    secret = str(uuid4())
    log = logging.getLogger("tests.sentry")
    try:
        with sqldb.engine.connect() as conn:
            conn.execute(text("SELECT CAST(:value AS integer)"), {"value": secret})
    except SQLAlchemyError as exc:
        if style == "argument":
            log.error("query failed: %s", exc)
        else:
            log.error(f"query failed: {exc}")
    log.error("later event")

    assert_reported_without(sentry, secret=secret)


def test_raw_driver_error_message_stays_out_of_sentry(server, sentry):
    """不經 SQLAlchemy 包裝的驅動例外，訊息沒有可辨認的前綴。"""
    secret = str(uuid4())
    conn = sqldb.engine.raw_connection()
    try:
        conn.cursor().execute("SELECT CAST(%s AS integer)", (secret,))
    except Exception:
        logging.getLogger("tests.sentry").exception("query failed")
    finally:
        conn.close()

    assert_reported_without(sentry, secret=secret)


# ====== 只靠端點自己的遮蔽 ======
def test_failed_login_write_sends_no_sid(server, inner_only):
    link(server)
    client = new_client()

    with session_inserts_fail():
        quietly(lambda: callback(client, server))

    assert_reported_without(inner_only, sid=server.sid)


def test_failed_revocation_lookup_on_the_pick_screen_sends_no_sid(server, inner_only):
    client, _ = picker(server)
    inner_only.items.clear()

    with table_unavailable("revoked_oidc_sid"):
        quietly(lambda: client.get("/dashboard/login/candidates"))

    assert_reported_without(inner_only, sid=server.sid)


def test_failed_event_processing_sends_no_event_token(server, inner_only):
    _, sid = login(server)
    inner_only.items.clear()

    with table_unavailable("revoked_oidc_sid"):
        res = deliver(revocation(server, sid))

    assert res.status_code == 500, res.text
    assert_reported_without(inner_only, event_token=EVENT_TOKEN, sid=sid)
    assert EVENT_TOKEN not in repr(get_settings())


@pytest.mark.parametrize(
    "claims",
    [pytest.param({"aud": ["some-other-client"]}, id="wrong-aud"), pytest.param({"exp": 1}, id="expired")],
)
def test_unacceptable_id_token_sends_no_sid(server, inner_only, claims):
    link(server)
    server.id_claims = claims

    callback(new_client(), server)

    assert_reported_without(inner_only, sid=server.sid)


# ====== 撤銷紀錄與 ID token ======
def test_a_later_event_keeps_earlier_revocations(server):
    link(server)
    revoked_sid = server.sid
    assert deliver(revocation(server, revoked_sid)).status_code == 202
    assert deliver(revocation(server, str(uuid4()))).status_code == 202
    client = new_client()

    callback(client, server)

    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []


def test_id_token_without_exp_is_refused(server):
    link(server)
    server.id_claims = {"exp": None}
    client = new_client()

    callback(client, server)

    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []
