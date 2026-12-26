"""後台路由的列舉與權限分類，給權限矩陣用。

路由取自跑起來的 app（不是 openapi，那份會漏掉 `include_in_schema=False` 的路由），權限由路由掛的 dependency 判斷。
新增路由時：
- 伺服器、頻道與個人區：按路徑比對預期權限與實際掛載的 dependency。
- 只掛「登入就好」的 dependency：必須登記在 `SESSION_ONLY` 或 `HANDLER_CHECKED`，寫明為什麼不需要更多權限。
- 什麼都沒掛：必須登記在 `PUBLIC`，寫明為什麼可以公開。
沒登記的一律讓矩陣失敗，訊息指出方法與路徑。
"""

from __future__ import annotations

import re
import typing
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi.routing import APIRoute, iter_route_contexts

import sentry_bootstrap
from tests.helpers.dashboard_setup import (
    BAN,
    KICK,
    MANAGE_CHANNELS,
    MANAGE_GUILD,
    MANAGE_MESSAGES,
    MANAGE_ROLES,
    MODERATE,
)


class Kind(StrEnum):
    PUBLIC = "public"  # 沒掛任何 dependency
    ANY_SESSION = "any_session"  # 只驗登入（Discord 或 Twitch 皆可）
    DISCORD_SESSION = "discord_session"  # 只驗有 Discord 身分的登入
    SECTION = "section"  # 伺服器區塊權限
    PERSONAL = "personal"  # 個人區
    CHANNEL = "channel"  # Twitch 頻道的實況主或 mod
    OPS = "ops"  # bot owner


@dataclass(frozen=True)
class Guard:
    kind: Kind
    #: SECTION：擁有其中任一項即可的 Discord 權限 bits
    bits: tuple[int, ...] = ()
    #: PERSONAL：要求有析域帳號（寫入）
    write: bool = False
    #: CHANNEL：只有實況主可以，mod 不行
    owner_only: bool = False
    #: CHANNEL：頻道還要是啟用狀態（權限之外的 409，不影響權限判斷）
    enabled: bool = False


class UnknownGuard(Exception):
    """路由掛了矩陣不認得的 dependency。"""


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    #: 路徑參數名稱 -> 型別註記
    path_params: dict[str, Any]
    guards: tuple[Guard, ...]
    unknown: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.method} {self.template}"

    @property
    def kind(self) -> Kind:
        kinds = {g.kind for g in self.guards}
        for kind in (Kind.OPS, Kind.SECTION, Kind.PERSONAL, Kind.CHANNEL, Kind.DISCORD_SESSION, Kind.ANY_SESSION):
            if kind in kinds:
                return kind
        return Kind.PUBLIC

    def one(self, kind: Kind) -> Guard:
        return next(g for g in self.guards if g.kind is kind)

    @property
    def owner_only(self) -> bool:
        return any(g.owner_only for g in self.guards)

    @property
    def write(self) -> bool:
        return any(g.write for g in self.guards)

    @property
    def bits(self) -> tuple[int, ...]:
        return self.one(Kind.SECTION).bits

    def url(self, **values: Any) -> str:
        """帶入路徑參數；沒指定的依型別給一個能通過型別驗證的值（不能因為 422 在權限檢查前就被擋掉）。"""

        def fill(match: re.Match[str]) -> str:
            name = match.group(1)
            return str(values[name] if name in values else _default_value(self.path_params.get(name)))

        out = re.sub(r"\{(\w+)(?::\w+)?\}", fill, self.template)
        if "{" in out:
            raise UnknownGuard(f"{self.label} 的路徑參數沒有填完：{out}")
        return out


def _default_value(annotation: Any) -> Any:
    if typing.get_origin(annotation) is typing.Literal:
        return typing.get_args(annotation)[0]
    return 1


# ---- 公開與只驗登入的登記 ----

#: 沒有任何 dependency 的路由。每條要寫明為什麼可以公開，以及它自己的門檻。
PUBLIC: dict[tuple[str, str], str] = {
    (
        "GET",
        "/dashboard/login/candidates",
    ): "析域登入選擇 Discord 的畫面，身分來自登入流程發的 dashboard_pick cookie，沒有 cookie 回 401",
    ("POST", "/dashboard/login/select"): "同上，完成選擇才建立 session；沒有 cookie 或候選不符不會建立",
    ("GET", "/dashboard/public/{username}"): "使用者自己在個人區開啟的公開頁，只回勾選的區塊；未開啟或查無一律 404",
}

#: 只驗登入就夠的路由：回應只含登入者自己的資料，或動作只影響自己。
SESSION_ONLY: dict[tuple[str, str], str] = {
    ("GET", "/dashboard/me"): "回傳登入者自己的身分",
    ("POST", "/dashboard/logout"): "只刪除自己的 session",
    ("GET", "/dashboard/channels"): "只列出這個 session 自己的與擔任 mod 的頻道",
    ("GET", "/dashboard/guilds"): "只列出 bot 所在、而且登入者符合進入條件的伺服器",
    ("GET", "/dashboard/personal/overview"): "只回登入者自己（與連結帳號）的資料",
    ("POST", "/dashboard/personal/link-click"): "只累加匿名的週統計，不帶任何使用者資料",
}

#: 掛了登入 dependency、但權限在 handler 內才判斷的路由；矩陣另有專門的案例。
HANDLER_CHECKED: dict[tuple[str, str], str] = {
    ("GET", "/dashboard/guilds/{guild_id}/sections"): "handler 內檢查進入條件，回傳依權限過濾的區塊",
    ("POST", "/dashboard/guilds/{guild_id}/warnings"): "權限依 body 的 kind 而定，handler 內逐種檢查",
}


# server-dashboard-roles-tickets-moderation-spec.md、server-dashboard-polls-spec.md 的權限表
GUILD_ROOT = "/dashboard/guilds/{guild_id}"
GUILD_ENTRY_BITS = (MANAGE_CHANNELS, MANAGE_ROLES, MANAGE_GUILD, MANAGE_MESSAGES, KICK, BAN, MODERATE)
GUILD_SECTIONS = {
    "/channel-notifies": (MANAGE_CHANNELS,),
    "/community-notifies": (MANAGE_CHANNELS,),
    "/dynamic-voice": (MANAGE_CHANNELS,),
    "/giveaways": (MANAGE_MESSAGES,),
    "/notifies": (MANAGE_CHANNELS,),
    "/polls": (MANAGE_MESSAGES,),
    "/reaction-roles": (MANAGE_ROLES,),
    "/settings": (MANAGE_GUILD,),
    "/tickets": (MANAGE_CHANNELS,),
    "/warnings": GUILD_ENTRY_BITS,
}
GUILD_ACTIONS = {
    ("GET", "/options"): (MANAGE_CHANNELS,),
    ("POST", "/preview"): (MANAGE_CHANNELS,),
    ("DELETE", "/warnings/{warning_id}"): (KICK, BAN, MANAGE_MESSAGES),
}

# twitch-mod-collaboration-spec.md〈mod 能做什麼〉及 twitch-chat-moderation-spec.md 的管理權限
CHANNEL_ROOT = "/dashboard/channels/{twitch_id}"
CHANNEL_SECTIONS = (
    "/audit",
    "/automod-blocks",
    "/blocked-terms",
    "/commands",
    "/enforcement",
    "/event-responses",
    "/moderation",
    "/regulars",
    "/stream-info",
    "/timers",
)
CHANNEL_ACCESS = {
    ("GET", ""): False,
    ("GET", "/forward"): False,
    ("GET", "/forward/options"): True,
    ("PUT", "/forward"): True,
    ("POST", "/disable"): True,
    ("POST", "/delete-data"): True,
    ("PUT", "/mod-collab"): True,
}

# personal-area-spec.md〈工具〉允許未連結帳號讀取既有資料，但鎖住修改。
PERSONAL_ROOT = "/dashboard/personal"
PERSONAL_TOOLS = ("/drive", "/netbird", "/playlists", "/public")
PERSONAL_RECORDS = ("/records", "/voice-ranking")


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _expected_guard(route: Route) -> Guard | None:
    key = (route.method, route.template)
    if key in PUBLIC:
        return Guard(Kind.PUBLIC)
    if key in HANDLER_CHECKED or key in (("GET", "/dashboard/guilds"), ("POST", "/dashboard/personal/link-click")):
        return Guard(Kind.DISCORD_SESSION)
    if key in SESSION_ONLY:
        return Guard(Kind.ANY_SESSION)

    if _under(route.template, GUILD_ROOT):
        path = route.template.removeprefix(GUILD_ROOT)
        bits = GUILD_ACTIONS.get((route.method, path))
        if bits is None:
            bits = next((bits for prefix, bits in GUILD_SECTIONS.items() if _under(path, prefix)), None)
        if bits is not None:
            return Guard(Kind.SECTION, bits=tuple(sorted(bits)))
    if _under(route.template, CHANNEL_ROOT):
        path = route.template.removeprefix(CHANNEL_ROOT)
        owner_only = CHANNEL_ACCESS.get((route.method, path))
        if owner_only is not None:
            return Guard(Kind.CHANNEL, owner_only=owner_only)
        if any(_under(path, prefix) for prefix in CHANNEL_SECTIONS):
            return Guard(Kind.CHANNEL)
    if _under(route.template, PERSONAL_ROOT):
        path = route.template.removeprefix(PERSONAL_ROOT)
        if any(_under(path, prefix) for prefix in PERSONAL_TOOLS):
            return Guard(Kind.PERSONAL, write=route.method != "GET")
        if route.method == "GET" and any(_under(path, prefix) for prefix in PERSONAL_RECORDS):
            return Guard(Kind.PERSONAL)
    if _under(route.template, "/dashboard/ops"):
        return Guard(Kind.OPS)
    return None


def _declared_guard(route: Route) -> Guard:
    bits = tuple(sorted(route.bits)) if route.kind is Kind.SECTION else ()
    return Guard(route.kind, bits=bits, write=route.write, owner_only=route.owner_only)


# ---- 列舉 ----


def _guard_of(call: Any) -> Guard | None:
    from starServer.dashboard import access, channels, ops, personal, session

    if call is session.require_any_session:
        return Guard(Kind.ANY_SESSION)
    if call is session.require_session:
        return Guard(Kind.DISCORD_SESSION)
    if call is channels.require_channel:
        return Guard(Kind.CHANNEL)
    if call is channels.require_enabled_channel:
        return Guard(Kind.CHANNEL, enabled=True)
    if call is channels.require_owner_channel:
        return Guard(Kind.CHANNEL, owner_only=True)
    if call is ops.require_bot_owner:
        return Guard(Kind.OPS)
    code = getattr(call, "__code__", None)
    if code is access.require_section(access.Section.NOTIFY).__code__:
        return Guard(Kind.SECTION, bits=_closure(call)["bits"])
    if code is personal.require_personal().__code__:
        return Guard(Kind.PERSONAL, write=_closure(call)["write"])
    return None


def _not_a_guard(call: Any) -> bool:
    """不擋任何人的 dependency。略過它們不影響分類：只掛這些的路由等同什麼都沒掛。"""
    # 只標記「這是 AI 對話」，讓錯誤回報遮蔽原文
    return call is sentry_bootstrap.ai_request


def _closure(call: Any) -> dict[str, Any]:
    return {n: c.cell_contents for n, c in zip(call.__code__.co_freevars, call.__closure__ or (), strict=False)}


def _dependencies(dependant: Any) -> list[Any]:
    calls = []
    for sub in dependant.dependencies:
        calls.append(sub.call)
        calls.extend(_dependencies(sub))
    return calls


def _path_params(dependant: Any) -> dict[str, Any]:
    """路徑參數名稱 -> 型別。參數可能宣告在 dependency 上（例如 guild_id 在權限 dependency），要連同子 dependency 一起找。"""
    params = {p.name: p.field_info.annotation for p in dependant.path_params}
    for sub in dependant.dependencies:
        params |= _path_params(sub)
    return params


def dashboard_routes(app: Any) -> list[Route]:
    """app 上所有 /dashboard/** 的路由，一個方法一筆；include 進來的 router 也展開。"""
    routes = []
    for rc in iter_route_contexts(app.router.routes):
        path = rc.path or ""
        if not (path == "/dashboard" or path.startswith("/dashboard/")):
            continue
        if not isinstance(rc.original_route, APIRoute):
            raise UnknownGuard(f"{path} 不是一般的 API 路由（{type(rc.original_route).__name__}），矩陣不知道怎麼打")
        guards, unknown = [], []
        for call in _dependencies(rc.dependant):
            if _not_a_guard(call):
                continue
            guard = _guard_of(call)
            if guard is None:
                unknown.append(getattr(call, "__qualname__", repr(call)))
            elif guard not in guards:
                guards.append(guard)
        params = _path_params(rc.dependant)
        for method in sorted(rc.methods or ()):
            routes.append(Route(method, path, params, tuple(guards), tuple(unknown)))
    return routes


def classification_problems(routes: list[Route]) -> list[str]:
    """路由與登記對不上的地方；空串列表示每條路由都有人負責。"""
    problems = []
    keys = {(r.method, r.template): r for r in routes}
    for r in routes:
        if r.unknown:
            problems.append(
                f"{r.label}：掛了矩陣不認得的 dependency {list(r.unknown)}，請在 e2e/routes.py 的 _guard_of 分類"
            )
        expected = _expected_guard(r)
        if expected is None:
            problems.append(f"{r.label}：權限對照表沒有對應規則")
        elif (actual := _declared_guard(r)) != expected:
            problems.append(f"{r.label}：預期權限 {expected}，實際掛載 {actual}")
    for registry, name in ((PUBLIC, "PUBLIC"), (SESSION_ONLY, "SESSION_ONLY"), (HANDLER_CHECKED, "HANDLER_CHECKED")):
        for key in registry:
            if key not in keys:
                problems.append(f"{name} 登記了不存在的路由 {key[0]} {key[1]}，請移除")
    return problems
