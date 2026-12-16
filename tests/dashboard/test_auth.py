"""伺服器管理後台 T-01：登入、session、登出、CSRF、CORS、錯誤格式（假 Discord，真實 PostgreSQL，交易結束後 rollback）。"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from sqlmodel import select

from starlib import sqldb as real_sqldb
from starlib.database import DashboardSession, OAuthToken
from starlib.database.postgresql.client import SQLRepository
from starlib.oauth import DiscordOAuth
from starlib.oauth.models import DiscordUser
from starlib.utils import nowtz
from starServer import dashboard
from starServer.dashboard import auth, db, session
from tests.helpers.dashboard_auth import (
    FRONTEND,
    STATE,
    USER_ID,
    client,  # noqa: F401  (fixture)
    encode_cookie,
    login,
    make_session,
    set_cookies,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")

OTHER_ID = "222222222222222222"


# ====== 設定 ======


# ====== DiscordUser、頭像 ======


# ====== next / origin ======
class TestSanitize:
    @pytest.mark.parametrize(
        "value",
        [
            "//evil.com",
            "https://evil.com",
            "/dashboardx",
            "/dashboard\\evil",
        ],
    )
    def test_next_rejected(self, value):
        assert auth.sanitize_next(value) == "/dashboard"

    def test_origin(self):
        assert auth.sanitize_origin("https://www.domalyze.net") == "https://www.domalyze.net"
        assert auth.sanitize_origin("https://evil.example") == FRONTEND
        assert auth.sanitize_origin(None) == FRONTEND


# ====== 錯誤格式、CSRF、CORS ======


class TestCsrf:
    def test_bad_origin(self, client):
        r = client.put("/dashboard/echo", json={"value": 1}, headers={"Origin": "https://memory.domalyze.net"})
        assert r.status_code == 400 and r.json() == {"error": "invalid_request"}

    def test_missing_origin(self, client):
        r = client.put("/dashboard/echo", json={"value": 1})
        assert r.status_code == 400


class TestCors:
    def test_disallowed_origin_gets_no_header(self, client):
        r = client.options(
            "/dashboard/echo", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "PUT"}
        )
        assert "access-control-allow-origin" not in r.headers


# ====== run_db / release_session ======
class TestRunDb:
    def test_releases_session_after_success_and_error(self, monkeypatch):
        calls = []
        monkeypatch.setattr(db, "sqldb", SimpleNamespace(release_session=lambda: calls.append(1)))

        def fail():
            raise ValueError("x")

        assert asyncio.run(db.run_db(lambda: 42)) == 42
        with pytest.raises(ValueError):
            asyncio.run(db.run_db(fail))
        assert len(calls) == 2

    def test_release_session_removes_scoped(self):
        from sqlalchemy.orm import scoped_session, sessionmaker

        scoped = scoped_session(sessionmaker(bind=real_sqldb.engine))
        scoped()
        SQLRepository(real_sqldb.engine, scoped).release_session()
        assert not scoped.registry.has()


# ====== 登入入口 ======
class TestLoginEntry:
    def test_redirects_to_discord_with_scopes_and_cookie(self, client):
        r = client.get(
            "/to/dashboard-login", params={"next": "/dashboard/guilds/9", "origin": "https://www.domalyze.net"}
        )
        assert r.status_code == 307
        location = r.headers["location"]
        assert location.startswith("https://discord.com/api/oauth2/authorize")
        assert "scope=identify&" in location or location.endswith("scope=identify")
        cookie = next(c for c in set_cookies(r) if c.startswith("dashboard_oauth="))
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie and "Max-Age=600" in cookie
        payload = json.loads(base64.urlsafe_b64decode(client.cookies["dashboard_oauth"]))
        assert payload["purpose"] == "login"
        assert payload["next"] == "/dashboard/guilds/9"
        assert payload["origin"] == "https://www.domalyze.net"
        assert f"state={payload['state']}" in location


# ====== 登入 callback ======
class TestLoginCallback:
    def test_login_creates_session_and_redirects(self, client, spy, repo):
        r = login(client, spy, next="/dashboard/guilds/1", origin="https://www.domalyze.net")

        assert r.status_code == 307
        assert r.headers["location"] == "https://www.domalyze.net/dashboard/guilds/1"
        cookies = set_cookies(r)
        sess = next(c for c in cookies if c.startswith("dashboard_session="))
        assert "HttpOnly" in sess and "Secure" in sess and "SameSite=lax" in sess and f"Max-Age={30 * 86400}" in sess
        assert any(c.startswith("dashboard_oauth=") and "Max-Age=0" in c for c in cookies)
        row = repo.session.exec(select(DashboardSession)).one()
        assert (row.discord_user_id, row.name, row.avatar) == (USER_ID, "Some One", "abc")
        assert spy.saved == []  # 不保存 Discord 授權

    def test_name_falls_back_to_username_and_default_avatar(self, client, spy, repo):
        spy.user = DiscordUser(id=USER_ID, username="plain", global_name=None, avatar=None)
        login(client, spy)
        me = client.get("/dashboard/me")
        assert me.status_code == 200
        assert me.json()["name"] == "plain"
        assert me.json()["avatar_url"].startswith("https://cdn.discordapp.com/embed/avatars/")

    def test_cancel_goes_to_origin_home(self, client, spy, repo):
        client.cookies.set("dashboard_oauth", encode_cookie(origin="https://www.domalyze.net"))
        r = client.get("/oauth/discord", params={"error": "access_denied", "state": STATE})
        assert r.headers["location"] == "https://www.domalyze.net/"
        assert not repo.session.exec(select(DashboardSession)).all()

    def test_tampered_cookie_is_revalidated(self, client, spy):
        r = login(client, spy, next="//evil.com", origin="https://evil.example")
        assert r.headers["location"] == f"{FRONTEND}/dashboard"

    def test_state_mismatch_returns_none(self, spy):
        request = SimpleNamespace(
            cookies={"dashboard_oauth": encode_cookie(state="other")}, query_params={"code": "c", "state": STATE}
        )
        assert asyncio.run(auth.handle_dashboard_oauth(request)) is None  # pyright: ignore[reportArgumentType]

    def test_exchange_failure_does_not_create_session(self, client, spy, repo):
        spy.exchange_error = Exception("bad code")
        r = login(client, spy)
        assert r.status_code == 400
        assert not repo.session.exec(select(DashboardSession)).all()

    def test_login_deletes_expired_sessions_only(self, client, spy, repo):
        make_session(repo, user_id=OTHER_ID, session_id="expired", last_used_ago=timedelta(days=31))
        make_session(repo, user_id=OTHER_ID, session_id="active", last_used_ago=timedelta(days=29))
        login(client, spy)
        ids = {row.session_id for row in repo.session.exec(select(DashboardSession)).all()}
        assert "expired" not in ids
        assert "active" in ids
        assert len(ids) == 2

    def test_switching_account_deletes_old_session(self, client, spy, repo):
        make_session(repo, user_id=OTHER_ID, session_id="old")
        client.cookies.set("dashboard_session", "old")
        login(client, spy)
        ids = {row.discord_user_id for row in repo.session.exec(select(DashboardSession)).all()}
        assert ids == {USER_ID}


# ====== session ======
class TestSession:
    def test_me(self, client, repo):
        make_session(repo)
        client.cookies.set("dashboard_session", "sid")
        r = client.get("/dashboard/me")
        assert r.status_code == 200
        assert r.json()["id"] == USER_ID and r.json()["name"] == "Some One"

    def test_no_cookie(self, client):
        r = client.get("/dashboard/me")
        assert r.status_code == 401 and r.json() == {"error": "session_expired"}

    def test_unknown_session(self, client):
        client.cookies.set("dashboard_session", "nope")
        r = client.get("/dashboard/me")
        assert r.status_code == 401 and r.json() == {"error": "session_expired"}
        assert any(c.startswith("dashboard_session=") and "Max-Age=0" in c for c in set_cookies(r))

    def test_sliding_renewal(self, client, repo):
        make_session(repo, last_used_ago=timedelta(days=29))
        client.cookies.set("dashboard_session", "sid")
        r = client.get("/dashboard/me")
        assert r.status_code == 200
        assert any(c.startswith("dashboard_session=sid") and f"Max-Age={30 * 86400}" in c for c in set_cookies(r))
        repo.session.expire_all()
        row = repo.session.get(DashboardSession, "sid", populate_existing=True)
        assert nowtz() - row.last_used_at < timedelta(minutes=1)
        # 再過 29 天沒到期的話，因為上次使用已經重算，所以仍有效
        row.last_used_at = nowtz() - timedelta(days=29)
        repo.session.commit()
        assert client.get("/dashboard/me").status_code == 200

    def test_expired_after_30_days(self, client, repo):
        make_session(repo, last_used_ago=timedelta(days=30, minutes=1))
        client.cookies.set("dashboard_session", "sid")
        r = client.get("/dashboard/me")
        assert r.status_code == 401 and r.json() == {"error": "session_expired"}
        assert repo.session.get(DashboardSession, "sid", populate_existing=True) is None

    def test_cookie_survives_exception_response(self, repo):
        """端點拋例外時，續期的 Set-Cookie 仍然要在回應上。"""
        app = FastAPI()
        dashboard.install(app)
        r2 = APIRouter(prefix="/dashboard")

        @r2.get("/fail")
        async def fail(info=Depends(session.require_session)):
            raise dashboard.errors.DashboardError(403, "no_permission")

        app.include_router(r2)
        make_session(repo)
        c = TestClient(app, base_url="https://testserver")
        c.cookies.set("dashboard_session", "sid")
        r = c.get("/dashboard/fail")
        assert r.status_code == 403
        assert any(x.startswith("dashboard_session=sid") for x in set_cookies(r))


# ====== 登出 ======
class TestLogout:
    def _token(self, repo, dashboard_env, user_id=USER_ID):
        repo.merge(
            OAuthToken(
                user_id=user_id,
                client_credential_id=dashboard_env.credential_id,
                access_token="tok-" + user_id,
                refresh_token="r",
                scope=["identify", "guilds"],
                expires_at=nowtz() + timedelta(days=1),
            )
        )

    def test_logout_invalidates_all_devices_without_revoking(self, client, spy, repo, dashboard_env):
        make_session(repo, session_id="a")
        make_session(repo, session_id="b")
        make_session(repo, user_id=OTHER_ID, session_id="other")
        self._token(repo, dashboard_env)  # 舊版留下的 token
        client.cookies.set("dashboard_session", "a")

        r = client.post("/dashboard/logout", headers={"Origin": FRONTEND})

        assert r.status_code == 200
        assert spy.revoked == []
        assert any(c.startswith("dashboard_session=") and "Max-Age=0" in c for c in set_cookies(r))
        assert not any("Max-Age=2592000" in c for c in set_cookies(r))
        repo.session.expire_all()
        assert repo.session.get(DashboardSession, "b", populate_existing=True) is None
        assert repo.session.get(DashboardSession, "other", populate_existing=True) is not None
        client.cookies.set("dashboard_session", "b")
        assert client.get("/dashboard/me").status_code == 401

    def test_logout_requires_origin(self, client, repo):
        make_session(repo)
        client.cookies.set("dashboard_session", "sid")
        assert client.post("/dashboard/logout").status_code == 400

    def test_logout_without_session(self, client):
        r = client.post("/dashboard/logout", headers={"Origin": FRONTEND})
        assert r.status_code == 401 and r.json() == {"error": "session_expired"}


# ====== revoke ======


# ====== 自動掃描 ======


# ====== bot_website 整合 ======


class TestBotWebsite:
    def test_dashboard_routes_mounted(self, site):
        assert site.get("/dashboard/me").json() == {"error": "session_expired"}
        assert site.get("/to/dashboard-login").status_code == 307

    def test_login_through_real_app(self, site, spy, repo):
        site.cookies.set("dashboard_oauth", encode_cookie())
        r = site.get("/oauth/discord", params={"code": "c", "state": STATE})
        assert r.headers["location"] == f"{FRONTEND}/dashboard/guilds/1"
        assert repo.session.exec(select(DashboardSession)).one().discord_user_id == USER_ID

    def test_state_mismatch_with_guild_id_is_bot_flow(self, site, spy):
        site.cookies.set("dashboard_oauth", encode_cookie(state="other"))
        r = site.get("/oauth/discord", params={"code": "c", "state": STATE, "guild_id": "1"})
        assert r.status_code == 200
        assert spy.saved == []

    def test_bot_flow_does_not_touch_token(self, site, spy, monkeypatch):
        async def must_not_call(self, code):
            raise AssertionError("bot 授權不該換 token")

        monkeypatch.setattr(DiscordOAuth, "exchange_code", must_not_call)
        r = site.get("/oauth/discord", params={"code": "c", "guild_id": "1", "permissions": "8"})
        assert r.status_code == 200
        assert "授權已完成" in r.text
        assert spy.saved == []
