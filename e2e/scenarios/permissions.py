"""後台權限矩陣：每條 /dashboard/** 路由，用不該通過的身分各打一次，要被擋下，而且資料庫完全沒變。

路由取自實際的 app（見 e2e/routes.py），權限規則取自路由掛的 dependency；新增的路由沒有登記時這裡就會紅。
請求先備齊權限以外的條件（Origin、Content-Type、型別正確的路徑參數），失敗訊息比對的是「錯誤碼」，
所以 401／403／404 一定是權限檢查回的，不是參數驗證（400）或別的錯誤。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import httpx

from e2e import dbstate
from e2e.context import SESSION_COOKIE, Ctx, Failure
from e2e.fakes import (
    BOT_OWNER,
    FRIEND,
    GUILD_ID,
    OTHER_GUILD_ID,
    OTHER_MEMBER,
    SINGLE_PERMISSION_MEMBERS,
    USER,
)
from e2e.routes import HANDLER_CHECKED, PUBLIC, Kind, Route, classification_problems, dashboard_routes
from e2e.scenarios import scenario
from starlib.database import DashboardSession, TwitchBotJoinChannel
from tests.helpers.dashboard_setup import make_session, make_twitch_session

#: 假 bot 不認得的伺服器
UNKNOWN_GUILD_ID = 9100000000009999
#: 三個 Twitch 帳號：頻道 A 的實況主、不相干的人、頻道 A 的 mod
CH_A, CH_STRANGER, CH_MOD = 5001, 5002, 5003

#: 權限檢查才會回的錯誤碼；正向對照用它判斷「請求有通過權限檢查」
GUARD_CODES = {
    "session_expired",
    "no_permission",
    "discord_required",
    "channel_forbidden",
    "channel_owner_only",
    "not_bot_owner",
    "domalyze_required",
    "bot_not_in_guild",
}


@dataclass(frozen=True)
class Principal:
    name: str
    cookie: str | None
    #: anon、stale（cookie 查無 session）、discord、twitch
    kind: str
    discord_id: int | None = None
    #: 在 GUILD_ID 擁有的 Discord 權限 bits（None 表示不是成員）
    bits: int | None = None


@contextmanager
def principals(ctx: Ctx) -> Iterator[dict[str, Principal]]:
    """各種身分的 session，離開時刪掉；每個 Discord 身分先打一次 /me，讓「本週使用紀錄」這類一次性寫入先發生。"""
    made: list[str] = []

    def discord(name: str, uid: int, bits: int | None) -> Principal:
        sid = f"matrix-{name}"
        make_session(ctx.db, user_id=str(uid), session_id=sid)
        made.append(sid)
        return Principal(name, sid, "discord", uid, bits)

    def twitch(name: str, twitch_id: int) -> Principal:
        sid = f"matrix-{name}"
        make_twitch_session(ctx.db, twitch_id=str(twitch_id), session_id=sid, login=name, name=name)
        made.append(sid)
        return Principal(name, sid, "twitch")

    people = {
        "anon": Principal("anon", None, "anon"),
        "stale": Principal("stale", "matrix-no-such-session", "stale"),
        "admin": Principal("admin", ctx.session_id, "discord", USER, 0x8),
        "friend": discord("friend", FRIEND, 0),
        "other_admin": discord("other_admin", OTHER_MEMBER, None),
        "bot_owner": discord("bot_owner", BOT_OWNER, None),
        "twitch_owner": twitch("twitch_owner", CH_A),
        "twitch_stranger": twitch("twitch_stranger", CH_STRANGER),
        "twitch_mod": twitch("twitch_mod", CH_MOD),
    }
    for key, (uid, bits) in SINGLE_PERMISSION_MEMBERS.items():
        people[f"only_{key}"] = discord(f"only_{key}", uid, bits)
    # mod 只在 bot 已加入、且開了 mod 協作的頻道才會被認得；啟用狀態也讓有權限的人能通過寫入端點的前置檢查
    ctx.db.merge(
        TwitchBotJoinChannel(twitch_id=CH_A, login="matrix_owner", display_name="Matrix Owner", state="enabled")
    )
    ctx.moderators.set(CH_A, (str(CH_MOD), "Matrix Mod"))
    try:
        yield people
    finally:
        ctx.moderators.lists.pop(CH_A, None)
        if (row := ctx.db.get(TwitchBotJoinChannel, (CH_A,))) is not None:
            ctx.db.delete(row)
        for sid in made:
            if (row := ctx.db.get(DashboardSession, (sid,))) is not None:
                ctx.db.delete(row)


class Client:
    """每次請求都明確指定 cookie，伺服器回的 Set-Cookie 不會影響下一次。"""

    def __init__(self, ctx: Ctx):
        self.http = httpx.Client(
            base_url=ctx.args.api_url, verify=False, headers={"Origin": ctx.args.frontend_url}, timeout=30
        )

    def send(self, p: Principal, method: str, url: str, json=None) -> httpx.Response:
        self.http.cookies.clear()
        headers = {} if p.cookie is None else {"Cookie": f"{SESSION_COOKIE}={p.cookie}"}
        kwargs = {"json": {} if json is None else json} if method in ("POST", "PUT", "PATCH") else {}
        return self.http.request(method, url, headers=headers, **kwargs)

    def close(self) -> None:
        self.http.close()


def _error(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


def _describe(response: httpx.Response) -> str:
    return f"{response.status_code} {response.text[:100]!r}"


@dataclass(frozen=True)
class Case:
    principal: str
    url_values: dict
    status: int
    code: str


def _denied(route: Route, people: dict[str, Principal]) -> list[Case]:
    """這條路由上不該通過的身分，與各自預期的 HTTP 狀態和錯誤碼。"""
    kind = route.kind
    cases = [Case(n, {}, 401, "session_expired") for n in ("anon", "stale")]
    twitch = [p for p in people.values() if p.kind == "twitch"]
    discord = [p for p in people.values() if p.kind == "discord"]

    if kind is Kind.ANY_SESSION:
        return cases
    if kind is Kind.OPS:
        return cases + [
            Case(p.name, {}, 403, "not_bot_owner") for p in (*twitch, *discord) if p.discord_id != BOT_OWNER
        ]
    if kind is Kind.CHANNEL:
        cases += [Case(p.name, {"twitch_id": CH_A}, 403, "channel_forbidden") for p in discord]
        cases.append(Case("twitch_stranger", {"twitch_id": CH_A}, 403, "channel_forbidden"))
        if route.owner_only:
            cases.append(Case("twitch_mod", {"twitch_id": CH_A}, 403, "channel_owner_only"))
        return cases
    # 其餘都要有 Discord 身分
    cases += [Case(p.name, {}, 403, "discord_required") for p in twitch]
    if kind is Kind.DISCORD_SESSION:
        return cases
    if kind is Kind.PERSONAL:
        if route.write:
            cases += [Case(p.name, {}, 403, "domalyze_required") for p in discord]
        return cases
    # SECTION
    for p in discord:
        member_bits = p.bits or 0
        if p.name != "admin" and not any(member_bits & b for b in route.bits):
            cases.append(Case(p.name, {"guild_id": GUILD_ID}, 403, "no_permission"))
    cases.append(Case("admin", {"guild_id": OTHER_GUILD_ID}, 403, "no_permission"))
    cases.append(Case("admin", {"guild_id": UNKNOWN_GUILD_ID}, 404, "bot_not_in_guild"))
    return cases


def _target_values(route: Route) -> dict:
    return {"guild_id": GUILD_ID, "twitch_id": CH_A}


def _allowed(route: Route, people: dict[str, Principal]) -> Principal | None:
    """正向對照用的身分：同一個請求，有權限的人不能被權限檢查擋下。只對不會改資料的 GET。"""
    if route.method != "GET":
        return None
    if route.kind is Kind.CHANNEL:
        return people["twitch_owner"]
    return None


def _check_classification(ctx: Ctx) -> list[Route]:
    from starServer import bot_website

    routes = dashboard_routes(bot_website.app)
    problems = classification_problems(routes)
    # 列舉不能漏：openapi 看得到的路由都要在列舉裡
    listed = {(r.method, r.template.replace(":int", "")) for r in routes}
    for path, methods in bot_website.app.openapi()["paths"].items():
        if not path.startswith("/dashboard"):
            continue
        for method in methods:
            if (method.upper(), path) not in listed:
                problems.append(f"{method.upper()} {path} 在 openapi 裡，列舉卻沒有")
    if problems:
        raise Failure("路由與權限登記對不上：\n  " + "\n  ".join(problems))
    return routes


def _report(violations: list[str], what: str) -> None:
    if violations:
        shown = violations[:12]
        more = f"\n  …還有 {len(violations) - 12} 筆" if len(violations) > 12 else ""
        raise Failure(f"{what}：{len(violations)} 筆不符\n  " + "\n  ".join(shown) + more)


@scenario("api")
def permission_matrix(ctx: Ctx) -> None:
    ctx.step("列舉 app 上的 /dashboard 路由並確認每條都有登記")
    routes = _check_classification(ctx)
    guarded = [r for r in routes if r.kind is not Kind.PUBLIC and (r.method, r.template) not in HANDLER_CHECKED]
    client = Client(ctx)
    violations: list[str] = []
    requests = 0
    try:
        with principals(ctx) as people, dbstate.watch_writes(ctx.db.engine) as watch:
            for p in people.values():
                if p.kind == "discord":
                    client.send(p, "GET", "/dashboard/me")
            ctx.step("逐條路由以不該通過的身分請求，確認被擋下且資料庫沒變")
            for route in guarded:
                mark = watch.mark()
                values = _target_values(route)
                for case in _denied(route, people):
                    url = route.url(**{**values, **case.url_values})
                    ctx.last_request = f"{route.method} {url} 以 {case.principal}"
                    response = client.send(people[case.principal], route.method, url)
                    requests += 1
                    if response.status_code != case.status or _error(response) != case.code:
                        violations.append(
                            f"{route.label} 以 {case.principal} 身分請求 {url}：預期 {case.status} {case.code}，實際 {_describe(response)}"
                        )
                if writes := watch.since(mark):
                    violations.append(f"{route.label} 的拒絕請求寫入了資料庫：{sorted(set(writes))}")
                allowed = _allowed(route, people)
                if allowed is not None:
                    url = route.url(**values)
                    response = client.send(allowed, route.method, url)
                    requests += 1
                    if response.status_code == 401 or _error(response) in GUARD_CODES:
                        violations.append(
                            f"{route.label} 以有權限的 {allowed.name} 身分請求 {url} 也被權限檢查擋下：{_describe(response)}，"
                            "矩陣的前提（請求本身是對的）不成立"
                        )
            ctx.step("彙整結果")
            _report(violations, f"權限矩陣（{len(guarded)} 條路由、{requests} 個請求）")
    finally:
        client.close()
    ctx.step("完成")
    print(
        f"        矩陣：{len(guarded)} 條路由、{requests} 個請求；另 {len(HANDLER_CHECKED)} 條 handler 內判斷、{len(PUBLIC)} 條公開"
    )


#: 各單一權限的成員在 /sections 看得到的區塊（依 Discord 權限的語意，不從產品的規則表推）
SECTIONS_BY_PERMISSION = {
    "channels": {"notify", "dynamic_voice", "tickets", "warnings"},
    "messages": {"warnings", "giveaways", "polls"},
    "roles": {"reaction_roles", "warnings"},
    "guild": {"settings", "warnings"},
    "kick": {"warnings"},
    "ban": {"warnings"},
    "moderate": {"warnings"},
}
#: 處罰種類 -> 唯一擁有該權限的成員（其他單一權限成員都不行）
PUNISH_MEMBER = {"warning": "messages", "timeout": "moderate", "kick": "kick", "ban": "ban"}


def _expect(violations: list[str], what: str, response: httpx.Response, status: int, code: str | None) -> None:
    if response.status_code != status or _error(response) != code:
        violations.append(f"{what}：預期 {status} {code}，實際 {_describe(response)}")


@scenario("api")
def permission_scoped(ctx: Ctx) -> None:
    """矩陣不涵蓋的：權限在 handler 內判斷的路由、只回自己資料的清單、個人區的他人資料、公開路由。"""
    client = Client(ctx)
    bad: list[str] = []
    guild = f"/dashboard/guilds/{GUILD_ID}"
    try:
        with principals(ctx) as people, dbstate.watch_writes(ctx.db.engine) as watch:
            for p in people.values():
                if p.kind == "discord":
                    client.send(p, "GET", "/dashboard/me")
            mark = watch.mark()

            ctx.step("/sections：每種單一權限只看得到對應的區塊")
            for key in SECTIONS_BY_PERMISSION:
                response = client.send(people[f"only_{key}"], "GET", f"{guild}/sections")
                got = {s["key"] for s in response.json().get("sections", [])} if response.status_code == 200 else None
                if got != SECTIONS_BY_PERMISSION[key]:
                    bad.append(
                        f"only_{key} 的 /sections：預期 {SECTIONS_BY_PERMISSION[key]}，實際 {_describe(response)}"
                    )
            for name, status, code in (
                ("friend", 403, "no_permission"),
                ("other_admin", 403, "no_permission"),
                ("anon", 401, "session_expired"),
                ("twitch_owner", 403, "discord_required"),
            ):
                _expect(
                    bad, f"{name} 的 /sections", client.send(people[name], "GET", f"{guild}/sections"), status, code
                )
            _expect(
                bad,
                "不存在的伺服器的 /sections",
                client.send(people["admin"], "GET", f"/dashboard/guilds/{UNKNOWN_GUILD_ID}/sections"),
                404,
                "bot_not_in_guild",
            )

            ctx.step("處罰端點：每種處罰只有對應權限的成員能通過權限檢查")
            for kind, member in PUNISH_MEMBER.items():
                # user_id 故意不合法：通過權限檢查的人會在參數驗證得到 400，沒通過的在這之前就是 403
                body = {"kind": kind, "user_id": "abc", "reason": "x"}
                for name, person in people.items():
                    if person.kind == "anon" or person.kind == "stale":
                        status, code = 401, "session_expired"
                    elif person.kind == "twitch":
                        status, code = 403, "discord_required"
                    elif name in ("admin", f"only_{member}"):
                        status, code = 400, "invalid_request"
                    else:
                        status, code = 403, "no_permission"
                    _expect(
                        bad,
                        f"POST warnings kind={kind} 以 {name}",
                        client.send(person, "POST", f"{guild}/warnings", json=body),
                        status,
                        code,
                    )
            _expect(
                bad,
                "POST warnings 不認得的 kind",
                client.send(people["admin"], "POST", f"{guild}/warnings", json={"kind": "x", "user_id": "1"}),
                400,
                "invalid_request",
            )

            ctx.step("清單只列出自己的資料")
            for name, expected in (
                ("admin", [GUILD_ID]),
                ("only_channels", [GUILD_ID]),
                ("friend", []),
                ("bot_owner", []),
                ("other_admin", [OTHER_GUILD_ID]),
            ):
                response = client.send(people[name], "GET", "/dashboard/guilds")
                ids = [int(g["id"]) for g in response.json().get("guilds", [])] if response.status_code == 200 else None
                if ids != expected:
                    bad.append(f"{name} 的 /guilds：預期 {expected}，實際 {_describe(response)}")
            for name, expected in (
                ("twitch_owner", [str(CH_A)]),
                ("twitch_stranger", [str(CH_STRANGER)]),
                ("friend", []),
            ):
                response = client.send(people[name], "GET", "/dashboard/channels")
                ids = [c["id"] for c in response.json().get("channels", [])] if response.status_code == 200 else None
                if ids != expected:
                    bad.append(f"{name} 的 /channels：預期 {expected}，實際 {_describe(response)}")

            ctx.step("個人區不能讀別人的資料")
            admin = people["admin"]
            for path in ("records/voice", "records/warnings", "records/polls"):
                _expect(
                    bad,
                    f"admin 讀別人的 {path}",
                    client.send(admin, "GET", f"/dashboard/personal/{path}?discord_id={FRIEND}"),
                    403,
                    "no_permission",
                )
            _expect(
                bad,
                "admin 讀自己不是成員的伺服器排行",
                client.send(admin, "GET", f"/dashboard/personal/voice-ranking/{OTHER_GUILD_ID}"),
                403,
                "not_member",
            )
            _expect(
                bad,
                "admin 讀不存在的伺服器排行",
                client.send(admin, "GET", f"/dashboard/personal/voice-ranking/{UNKNOWN_GUILD_ID}"),
                404,
                "bot_not_in_guild",
            )

            ctx.step("bot owner 進得了營運區")
            _expect(
                bad,
                "bot_owner 的 /ops/channels",
                client.send(people["bot_owner"], "GET", "/dashboard/ops/channels"),
                200,
                None,
            )

            ctx.step("公開路由有自己的門檻")
            anon = people["anon"]
            _expect(
                bad,
                "login/candidates 沒有 pick cookie",
                client.send(anon, "GET", "/dashboard/login/candidates"),
                401,
                "pick_expired",
            )
            _expect(
                bad,
                "login/select 沒有 pick cookie",
                client.send(anon, "POST", "/dashboard/login/select", json={"discord_user_id": str(USER)}),
                401,
                "pick_expired",
            )
            _expect(
                bad, "不存在的公開頁", client.send(anon, "GET", "/dashboard/public/matrix-nobody"), 404, "not_found"
            )
            _expect(
                bad,
                "公開頁不給 session 也一樣",
                client.send(admin, "GET", "/dashboard/public/matrix-nobody"),
                404,
                "not_found",
            )

            if writes := watch.since(mark):
                bad.append(f"被擋下的請求寫入了資料庫：{sorted(set(writes))}")
            ctx.step("彙整結果")
            _report(bad, "權限矩陣以外的案例")
    finally:
        client.close()
