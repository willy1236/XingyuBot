"""情境共用的 `Ctx`：HTTP client、瀏覽器頁面，以及讓失敗輸出指到步驟的 `step()`。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING, Any

import httpx

from e2e.args import TIMEOUT_ACTION, TIMEOUT_PAGE, Args

if TYPE_CHECKING:
    from redis import Redis

    from e2e.fake_twitch import FakeTwitch
    from starlib.database.postgresql.client import SQLRepository

SESSION_COOKIE = "dashboard_session"


class Failure(Exception):
    """情境的斷言失敗，訊息寫明預期與實際。"""


def wait_until[T](check: Callable[[], T | None], what: str, timeout: float = 5) -> T:
    deadline = monotonic() + timeout
    waiter = Event()
    while not (result := check()):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Failure(f"{what}：{timeout} 秒內未發生")
        waiter.wait(min(remaining, 0.05))
    return result


@dataclass
class Ctx:
    args: Args
    session_id: str
    http: httpx.Client
    db: SQLRepository  # 暫時資料庫，給要改資料的情境
    bot: Any = None  # 真的 DiscordBot（連假 Discord）
    moderators: Any = None  # tests.helpers.dashboard_setup.FakeModerators：Twitch mod 名單
    browser_context: Any = None  # playwright BrowserContext；API 情境不需要
    discord: Any = None  # fake_discord.FakeDiscord：送指令、訊息，看 bot 發出的 REST
    twitch: FakeTwitch | None = None
    redis: Redis | None = None
    current_step: str = "（尚未開始）"
    last_request: str = ""
    _page: Any = field(default=None, repr=False)

    def step(self, name: str) -> None:
        self.current_step = name

    # ---- API ----
    def api(self, method: str, path: str, *, expect: int = 200, **kwargs) -> Any:
        """呼叫 API 並回傳 JSON；HTTP 狀態不是預期值就失敗，訊息含狀態與回應內容。"""
        response = self.request(method, path, expect=expect, **kwargs)
        return response.json() if response.content else None

    def request(self, method: str, path: str, *, expect: int = 200, **kwargs) -> httpx.Response:
        response = self.http.request(method, path, **kwargs)
        self.last_request = f"{method} {path} → HTTP {response.status_code}"
        if response.status_code != expect:
            raise Failure(f"{method} {path} 回 HTTP {response.status_code}（預期 {expect}）：{response.text[:300]}")
        return response

    def expect(self, actual: Any, expected: Any, what: str) -> None:
        if actual != expected:
            raise Failure(f"{what}：預期 {expected!r}，實際 {actual!r}")

    # ---- 瀏覽器 ----
    @property
    def page(self):
        if self._page is None:
            self._page = self.browser_context.new_page()
            self._page.set_default_timeout(TIMEOUT_ACTION * 1000)
            self._page.set_default_navigation_timeout(TIMEOUT_PAGE * 1000)
        return self._page

    def goto(self, path: str) -> None:
        self.page.goto(self.args.frontend_url + path, wait_until="domcontentloaded")

    def close(self) -> None:
        if self._page is not None:
            self._page.close()
            self._page = None
