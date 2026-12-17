"""用 `@scenario(kind)` 標記情境，載入情境模組時註冊。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from e2e.context import Ctx


@dataclass(frozen=True)
class Scenario:
    name: str
    kind: str
    run: Callable[[Ctx], None]
    requires_redis: bool = False


REGISTRY: list[Scenario] = []


def scenario(kind: str, *, requires_redis: bool = False):
    def register(fn: Callable[[Ctx], None]) -> Callable[[Ctx], None]:
        REGISTRY.append(Scenario(f"{kind}/{fn.__name__}", kind, fn, requires_redis))
        return fn

    return register


def load_all() -> list[Scenario]:
    from e2e.scenarios import (  # noqa: F401  import 時註冊
        api,
        dashboard,
        dashboard_writes,
        discord_commands,
        eventsub,
        login,
        permissions,
        twitch_chat,
    )

    return REGISTRY
