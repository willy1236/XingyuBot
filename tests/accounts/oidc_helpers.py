"""析域登入與登出事件測試共用：設定指向假 auth server，走完整登入流程、送出帳號事件。

受測行為只透過 HTTP 與資料庫觀察。這裡不把 `sqldb` 換成交易內的 repo：寫入暫時資料庫並在測試前後清掉，
受測程式不論從哪個模組取用 `sqldb` 都看到同一份資料。
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text
from sqlmodel import Session, select

from starlib import sclient, sqldb
from starlib.database import APIType, DashboardSession, TwitchBotJoinChannel, WebsiteWeeklyActivity
from starlib.identity import LinkedPassport, ResolvedAccount
from starlib.settings import get_settings
from starServer import bot_website
from starServer.dashboard import domalyze_login
from tests.helpers import temp_db
from tests.helpers.accounts import OTHER_ID, FakeBot, account
from tests.helpers.auth_server import (
    CLIENT_ID,
    SESSION_REVOKED,
    SET_CONTENT_TYPE,
    SET_KID,
    FakeAuthServer,
    ec_key,
    fake_auth_server,
    sign,
)
from tests.helpers.dashboard_auth import FRONTEND, ORIGINS, USER_ID
from tests.helpers.dashboard_setup import install_fakes

EVENT_TOKEN = "test-security-event-token-0123456789"
HEADERS = {"Origin": FRONTEND}
ORIGIN = "https://www.domalyze.net"
NEXT = "/dashboard/guilds/1"
TWITCH_PASSPORT_ID = "930000001"


def point_settings_at(monkeypatch, server: FakeAuthServer, *, event_token: str | None = EVENT_TOKEN) -> None:
    """以環境變數設定 OIDC client 與事件 token；呼叫端要在測試結束後 `get_settings.cache_clear()`。"""
    env = {
        "DASHBOARD_OIDC_ISSUER": server.issuer,
        "AUTH_PUBLIC_URL": server.issuer,
        "DASHBOARD_OIDC_CLIENT_ID": CLIENT_ID,
        "DASHBOARD_OIDC_CLIENT_SECRET": "s3cret",
        "DASHBOARD_OIDC_REDIRECT_URI": "https://api.test/oauth/domalyze",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if event_token is None:
        monkeypatch.delenv("DASHBOARD_SECURITY_EVENT_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_SECURITY_EVENT_TOKEN", event_token)
    get_settings.cache_clear()
    monkeypatch.setattr(domalyze_login, "_discovery", None, raising=False)


def _clean() -> None:
    temp_db.assert_test_database(sqldb.engine.url.database)
    with Session(sqldb.engine) as s:
        s.exec(delete(DashboardSession))
        s.exec(delete(WebsiteWeeklyActivity))
        s.exec(delete(TwitchBotJoinChannel).where(TwitchBotJoinChannel.twitch_id == int(TWITCH_PASSPORT_ID)))
        s.commit()


@pytest.fixture
def server(monkeypatch):
    fake = fake_auth_server()
    fake.reset()
    credential_id = sqldb.get_oauth_client(APIType.Discord, 4).credential_id
    sqldb.release_session()
    installed = install_fakes(
        monkeypatch.setattr, frontend_url=FRONTEND, allowed_origins=ORIGINS, credential_id=credential_id
    )
    fake.directory = installed.directory
    monkeypatch.setattr(sclient, "bot", FakeBot({int(USER_ID): ("Some One", "abc"), int(OTHER_ID): ("Other", None)}))
    point_settings_at(monkeypatch, fake)
    _clean()
    yield fake
    _clean()
    monkeypatch.undo()
    get_settings.cache_clear()


def new_client() -> TestClient:
    """一個獨立的瀏覽器，打正式的 website app。"""
    return TestClient(bot_website.app, base_url="https://testserver", follow_redirects=False)


# ====== 登入 ======
def link(server: FakeAuthServer, path: str = "single", account_id=None):
    """讓假 auth server 認得一個域民。path：single（一個 Discord）、multi（兩個）、discordless（只連 Twitch）。"""
    server.account_id = account_id or uuid4()
    ids = {"single": (int(USER_ID),), "multi": (int(USER_ID), int(OTHER_ID)), "discordless": ()}[path]
    acc = account(server.account_id, discord_ids=ids)
    if path == "discordless":
        acc.__dict__.update(twitch_passports=(LinkedPassport(TWITCH_PASSPORT_ID, "Alpha"),))
    server.directory.by_account_id[server.account_id] = ResolvedAccount(acc)
    return acc


def callback(client: TestClient, server: FakeAuthServer):
    """從登入入口走到 /oauth/domalyze，回傳 callback 的回應。"""
    res = client.get("/to/dashboard-domalyze-login", params={"next": NEXT, "origin": ORIGIN})
    query = parse_qs(urlparse(res.headers["location"]).query)
    server.nonce = query.get("nonce", [None])[0]
    return client.get("/oauth/domalyze", params={"code": "c", "state": query["state"][0]})


def select_discord(client: TestClient, discord_id: str = USER_ID):
    return client.post("/dashboard/login/select", json={"discord_user_id": discord_id}, headers=HEADERS)


def login(server: FakeAuthServer, path: str = "single", *, sid: str | None = None, account_id=None):
    """完整登入一次，回傳 (瀏覽器, sid)。每次登入預設是新的 sid。"""
    link(server, path, account_id)
    server.sid = sid or str(uuid4())
    client = new_client()
    res = callback(client, server)
    if path == "multi":
        assert urlparse(res.headers["location"]).path == "/dashboard-login/select", res.headers["location"]
        selected = select_discord(client)
        assert selected.status_code == 200, selected.text
    assert alive(client), f"{path} 登入後應該有可用的 session：{res.headers.get('location')}"
    return client, server.sid


def me_status(client: TestClient) -> int:
    """用瀏覽器目前的 session cookie 呼叫 /dashboard/me；不讓回應改掉瀏覽器的 cookie。"""
    cookie = client.cookies.get("dashboard_session")
    if cookie is None:
        return 401
    probe = new_client()
    return probe.get("/dashboard/me", headers={"Cookie": f"dashboard_session={cookie}"}).status_code


def alive(client: TestClient) -> bool:
    status = me_status(client)
    assert status in (200, 401), f"/dashboard/me 回 {status}"
    return status == 200


def session_rows(account_id=None) -> list:
    """資料庫裡的 session；給 account_id 時只看該域民。"""
    with Session(sqldb.engine) as s:
        query = select(DashboardSession)
        if account_id is not None:
            query = query.where(DashboardSession.account_id == account_id)
        return list(s.exec(query).all())


def stored_sids(account_id) -> list[str]:
    with sqldb.engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT oidc_sid FROM credentials.dashboard_session WHERE account_id = :a"), {"a": account_id}
            ).scalars()
        )


# ====== 帳號事件 ======
def set_claims(server: FakeAuthServer, sid: str, **overrides) -> dict:
    return {
        "iss": server.issuer,
        "aud": CLIENT_ID,
        "iat": int(time.time()),
        "jti": str(uuid4()),
        "sub_id": {"format": "opaque", "id": sid},
        "events": {SESSION_REVOKED: {}},
    } | overrides


def set_header(**overrides) -> dict:
    header = {"alg": "ES256", "typ": "secevent+jwt", "kid": SET_KID} | overrides
    return {k: v for k, v in header.items() if v is not None}


def revocation(server: FakeAuthServer, sid: str, **overrides) -> str:
    """auth server 會送的合法 SET。"""
    return sign(set_header(), set_claims(server, sid, **overrides), ec_key())


def event_headers(token: str = EVENT_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": SET_CONTENT_TYPE, "Accept": "application/json"}


def deliver(body: str, headers: dict[str, str] | None = None):
    """照 auth server 的方式送出：沒有 Origin、沒有 cookie。"""
    return new_client().post("/security-events", content=body, headers=event_headers() if headers is None else headers)
