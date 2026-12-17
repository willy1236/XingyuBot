"""登入情境從授權入口走到 callback、cookie 與真實 session 資料。"""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import delete
from sqlmodel import select

from e2e.context import SESSION_COOKIE, Ctx
from e2e.fake_oauth import Provider, provider
from e2e.fakes import FIRST_USE, FRIEND, SINGLE_PERMISSION_MEMBERS, TICKET_MANAGER
from e2e.scenarios import scenario
from starlib.database import APIType, DashboardSession, OAuthToken, TwitchBotJoinChannel
from starlib.identity import Account, LinkedPassport, ResolvedAccount
from starlib.identity.resolver import get_directory
from starlib.oauth import DiscordOAuth, TwitchOAuth
from starServer.dashboard import auth, config, domalyze_login, twitch_login
from tests.helpers.dashboard_setup import make_session

NEXT = "/dashboard/guilds"
DISCORD_ID = str(SINGLE_PERMISSION_MEMBERS["guild"][0])
TWITCH_ID = "920000001"
DISCORD_USER = {"id": DISCORD_ID, "username": "e2e-admin", "global_name": "E2E Admin", "avatar": None}
TWITCH_USER = {
    "id": TWITCH_ID,
    "login": "e2e_streamer",
    "display_name": "E2E Streamer",
    "type": "",
    "broadcaster_type": "",
    "description": "",
    "profile_image_url": "",
    "view_count": 0,
    "created_at": "2026-01-01T00:00:00Z",
}


@contextmanager
def _oauth(ctx: Ctx, kind: str) -> Iterator[Provider]:
    oauth, module, source, seq, user = (
        (DiscordOAuth, auth, APIType.Discord, config.DISCORD_OAUTH_SEQ, DISCORD_USER)
        if kind == "discord"
        else (TwitchOAuth, twitch_login, APIType.Twitch, config.TWITCH_OAUTH_SEQ, TWITCH_USER)
    )
    redirect = f"{ctx.args.api_url}/oauth/{kind}"
    record = ctx.db.get_oauth_client(source, seq).model_copy(update={"redirect_uri": redirect})
    with provider(redirect, user) as fake, ExitStack() as stack:
        for name, url in {
            "auth_url": f"{fake.url}/authorize",
            "token_url": f"{fake.url}/token",
            "api_url": fake.url,
            "revoke_url": f"{fake.url}/revoke",
        }.items():
            stack.enter_context(patch.object(oauth, name, url, create=True))
        stack.enter_context(patch.object(module, "_oauth_client_cache", record))
        yield fake


@contextmanager
def _oidc(ctx: Ctx, *, suspended: bool = False) -> Iterator[Provider]:
    account_id = uuid4()
    account = Account(
        account_id,
        "e2e-citizen",
        ("member",),
        suspended,
        discord_passports=(LinkedPassport(str(FIRST_USE), None), LinkedPassport(str(FRIEND), None)),
    )
    directory = get_directory()
    directory.by_account_id[account_id] = ResolvedAccount(account)
    redirect = f"{ctx.args.api_url}/oauth/domalyze"
    try:
        with provider(redirect, {"sub": str(account_id)}) as fake, ExitStack() as stack:
            stack.enter_context(
                patch.object(config, "oidc_settings", lambda: (fake.url, "e2e-client", "e2e-secret", redirect))
            )
            stack.enter_context(patch.object(domalyze_login, "_discovery", None))
            stack.enter_context(patch.object(domalyze_login, "_pending", {}))
            yield fake
    finally:
        directory.by_account_id.pop(account_id, None)
        ctx.db.session.execute(delete(DashboardSession).where(DashboardSession.account_id == account_id))
        ctx.db.session.commit()


def _client(ctx: Ctx) -> httpx.Client:
    return httpx.Client(
        base_url=ctx.args.api_url, verify=False, headers={"Origin": ctx.args.frontend_url}, timeout=10, trust_env=False
    )


def _flow(ctx: Ctx, client: httpx.Client, fake: Provider, entry: str, next_path: str = NEXT) -> httpx.Response:
    start = client.get(entry, params={"next": next_path, "origin": ctx.args.frontend_url})
    ctx.expect(start.status_code, 307, "登入入口的 redirect 狀態")
    authorize = start.headers["location"]
    ctx.expect(authorize.split("?", 1)[0], f"{fake.url}/authorize", "授權導向本機提供者")
    allowed = client.get(authorize)
    ctx.expect(allowed.status_code, 302, "授權提供者的 callback redirect")
    callback = allowed.headers["location"]
    ctx.expect(callback.split("?", 1)[0], fake.redirect_uri, "授權 redirect 帶回應用程式 callback")
    return client.get(callback)


def _expired(ctx: Ctx, response: httpx.Response, reason: str) -> None:
    ctx.expect((response.status_code, response.json()), (401, {"error": "session_expired"}), reason)


def _logout(ctx: Ctx, client: httpx.Client) -> None:
    sid = client.cookies[SESSION_COOKIE]
    ctx.expect(client.post("/dashboard/logout").status_code, 200, "登入後登出")
    ctx.expect(client.cookies.get(SESSION_COOKIE), None, "登出後清除 session cookie")
    _expired(
        ctx, client.get("/dashboard/me", headers={"Cookie": f"{SESSION_COOKIE}={sid}"}), "重送登出前的 session 被拒絕"
    )


@scenario("dashboard")
def discord_login_cookie(ctx: Ctx) -> None:
    ctx.browser_context.clear_cookies()
    ctx.browser_context.route(
        "**/*",
        lambda route: (
            route.continue_() if urlsplit(route.request.url).hostname in {"localhost", "127.0.0.1"} else route.abort()
        ),
    )
    with _oauth(ctx, "discord") as fake:
        try:
            ctx.step("從瀏覽器登入頁走 Discord 授權和 callback")
            page = ctx.page
            ctx.goto(f"/dashboard-login?next={NEXT}")
            page.get_by_role("link", name="以 Discord 登入").click()
            page.wait_for_url(f"{ctx.args.frontend_url}{NEXT}", wait_until="domcontentloaded")
            ctx.expect(fake.authorize[0].get("scope"), ["identify"], "Discord 登入只要求 identify")
            cookies = {item["name"]: item for item in ctx.browser_context.cookies(ctx.args.api_url)}
            cookie = cookies.get(SESSION_COOKIE)
            ctx.expect(
                (cookie["httpOnly"], cookie["secure"], cookie["sameSite"]) if cookie else None,
                (True, True, "Lax"),
                "Discord 登入的瀏覽器 session cookie 安全屬性",
            )
            ctx.expect("dashboard_oauth" in cookies, False, "Discord callback 清除暫時授權 cookie")

            ctx.step("由頁面發出跨來源 API 請求，登入與登出使用瀏覽器 cookie")

            def fetch(path: str, method: str = "GET") -> dict:
                return page.evaluate(
                    """async ([url, method]) => {
                    const response = await fetch(url, { method, credentials: 'include' });
                    return { status: response.status, body: await response.json() };
                }""",
                    [f"{ctx.args.api_url}{path}", method],
                )

            status = fetch("/dashboard/me")
            ctx.expect(
                (status["status"], status["body"].get("id")), (200, DISCORD_ID), "瀏覽器 cookie 換到 Discord 帳號"
            )
            ctx.expect(fetch("/dashboard/logout", "POST")["status"], 200, "瀏覽器登出")
            ctx.expect(
                fetch("/dashboard/me"),
                {"status": 401, "body": {"error": "session_expired"}},
                "瀏覽器登出後不能讀取身分",
            )
            with _client(ctx) as replay:
                _expired(
                    ctx,
                    replay.get("/dashboard/me", headers={"Cookie": f"{SESSION_COOKIE}={cookie['value']}"}),
                    "Discord 登出的舊 session 被拒絕",
                )
        finally:
            ctx.db.session.execute(delete(DashboardSession).where(DashboardSession.discord_user_id == DISCORD_ID))
            ctx.db.session.commit()


@scenario("api")
def twitch_login_session(ctx: Ctx) -> None:
    with _client(ctx) as client, _oauth(ctx, "twitch") as fake:
        try:
            ctx.step("Twitch 使用空 scope 登入，取得身分但不保存 token")
            response = _flow(ctx, client, fake, "/to/dashboard-twitch-login", "/dashboard")
            ctx.expect(
                (response.status_code, response.headers.get("location")),
                (307, f"{ctx.args.frontend_url}/dashboard"),
                "Twitch 登入導向指定頁面",
            )
            ctx.expect(fake.authorize[0].get("scope"), None, "Twitch 登入不要求 scope")
            ctx.expect(client.cookies.get("dashboard_twitch_oauth"), None, "Twitch callback 清除暫時授權 cookie")
            user = client.get("/dashboard/me").json()
            ctx.expect(
                (user.get("login_method"), user.get("discord"), user.get("twitch")),
                ("twitch", None, {"id": TWITCH_ID, "login": TWITCH_USER["login"]}),
                "Twitch 登入 API 身分",
            )
            channel = ctx.db.get(TwitchBotJoinChannel, (int(TWITCH_ID),))
            ctx.expect(channel.state if channel else None, "inactive", "只登入不替實況主啟用 bot")
            tokens = ctx.db.session.exec(select(OAuthToken).where(OAuthToken.user_id == TWITCH_ID)).all()
            ctx.expect(len(tokens), 0, "Twitch 登入不保存任何 OAuth token")
            _logout(ctx, client)
        finally:
            ctx.db.session.execute(delete(DashboardSession).where(DashboardSession.twitch_user_id == TWITCH_ID))
            ctx.db.session.execute(delete(OAuthToken).where(OAuthToken.user_id == TWITCH_ID))
            ctx.db.session.execute(delete(TwitchBotJoinChannel).where(TwitchBotJoinChannel.twitch_id == int(TWITCH_ID)))
            ctx.db.session.commit()


@scenario("api")
def domalyze_login_select(ctx: Ctx) -> None:
    old = make_session(ctx.db, user_id=str(TICKET_MANAGER), session_id="e2e-before-domalyze-login")
    with _client(ctx) as client, _oidc(ctx) as fake:
        try:
            client.cookies.set(SESSION_COOKIE, old, domain="localhost.local", path="/")
            ctx.expect(client.get("/dashboard/me").json().get("id"), str(TICKET_MANAGER), "換帳號前的舊 session")
            ctx.step("析域 OIDC 授權後選擇其中一個 Discord 帳號")
            redirected = _flow(ctx, client, fake, "/to/dashboard-domalyze-login")
            ctx.expect(
                urlsplit(redirected.headers["location"]).path,
                "/dashboard-login/select",
                "多個 Discord 時導向候選選擇頁",
            )
            ctx.expect(fake.authorize[0].get("code_challenge_method"), ["S256"], "析域登入使用 PKCE S256")
            ctx.expect(bool(fake.exchanges[0].get("code_verifier")), True, "析域交換授權碼送出 PKCE verifier")
            candidates = client.get("/dashboard/login/candidates").json()["candidates"]
            ctx.expect({item["id"] for item in candidates}, {str(FRIEND), str(FIRST_USE)}, "析域候選只列連結帳號")
            rejected = client.post("/dashboard/login/select", json={"discord_user_id": str(TICKET_MANAGER)})
            ctx.expect(
                (rejected.status_code, rejected.json().get("error")),
                (400, "invalid_candidate"),
                "析域登入拒絕選擇未連結的 Discord",
            )
            chosen = client.post("/dashboard/login/select", json={"discord_user_id": str(FIRST_USE)})
            ctx.expect(
                (chosen.status_code, chosen.json().get("redirect")),
                (200, f"{ctx.args.frontend_url}{NEXT}"),
                "選定 Discord 後回到原先頁面",
            )
            ctx.expect(client.cookies.get("dashboard_pick"), None, "選定後清除候選 cookie")
            me = client.get("/dashboard/me").json()
            ctx.expect(
                (me.get("id"), me.get("login_method"), me.get("account")),
                (str(FIRST_USE), "domalyze", {"username": "e2e-citizen"}),
                "析域登入 API 身分",
            )
            with _client(ctx) as replay:
                _expired(
                    ctx,
                    replay.get("/dashboard/me", headers={"Cookie": f"{SESSION_COOKIE}={old}"}),
                    "換帳號後的舊 session 已失效",
                )
            _logout(ctx, client)
        finally:
            ctx.db.session.execute(delete(DashboardSession).where(DashboardSession.session_id == old))
            ctx.db.session.commit()


@scenario("api")
def login_refusals(ctx: Ctx) -> None:
    cases = (
        ("cancel", False, "domalyze_denied"),
        ("fail", False, "domalyze_unavailable"),
        ("success", True, "domalyze_denied"),
    )
    with _client(ctx) as client:
        for outcome, suspended, notice in cases:
            ctx.step(f"析域登入拒絕：{'停權帳號' if suspended else outcome}")
            with _oidc(ctx, suspended=suspended) as fake:
                fake.outcome = outcome
                response = _flow(ctx, client, fake, "/to/dashboard-domalyze-login")
                target = urlsplit(response.headers["location"])
                ctx.expect(
                    (response.status_code, target.path, parse_qs(target.query).get("notice")),
                    (307, "/dashboard-login", [notice]),
                    "析域拒絕後的登入頁與原因",
                )
                ctx.expect(client.cookies.get("dashboard_oidc"), None, "析域拒絕後清除暫時授權 cookie")
                _expired(ctx, client.get("/dashboard/me"), "析域拒絕後仍未登入")
        for outcome in ("cancel", "fail"):
            with _oauth(ctx, "twitch") as fake:
                fake.outcome = outcome
                response = _flow(ctx, client, fake, "/to/dashboard-twitch-login")
                ctx.expect(
                    (response.status_code, response.headers.get("location")),
                    (307, f"{ctx.args.frontend_url}/dashboard-login"),
                    "Twitch 取消或交換失敗回到登入頁",
                )
                ctx.expect(len(fake.exchanges), int(outcome == "fail"), "Twitch 取消不交換授權碼")
                _expired(ctx, client.get("/dashboard/me"), "Twitch 拒絕後仍未登入")
        with _oauth(ctx, "discord") as fake:
            fake.outcome = "cancel"
            response = _flow(ctx, client, fake, "/to/dashboard-login")
            ctx.expect(
                (response.status_code, response.headers.get("location")),
                (307, f"{ctx.args.frontend_url}/"),
                "Discord 取消按官網規格回首頁",
            )
            ctx.expect(fake.exchanges, [], "Discord 取消不交換授權碼")
            _expired(ctx, client.get("/dashboard/me"), "Discord 取消後仍未登入")
