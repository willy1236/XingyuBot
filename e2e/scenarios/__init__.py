"""用 `@scenario(kind)` 標記情境，載入情境模組時註冊。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import import_module
from pkgutil import iter_modules

from e2e.context import Ctx


@dataclass(frozen=True)
class Scenario:
    name: str
    kind: str
    run: Callable[[Ctx], None]
    requires_redis: bool = False
    #: 非空時整個情境在獨立的子 process 跑，環境變數疊在目前的環境上（設定在 import 時讀取，同 process 無法切換）
    env: dict[str, str] = field(default_factory=dict)


REGISTRY: list[Scenario] = []


def scenario(kind: str, *, requires_redis: bool = False, env: dict[str, str] | None = None):
    def register(fn: Callable[[Ctx], None]) -> Callable[[Ctx], None]:
        REGISTRY.append(Scenario(f"{kind}/{fn.__name__}", kind, fn, requires_redis, dict(env or {})))
        return fn

    return register


def load_all() -> list[Scenario]:
    for module in sorted(iter_modules(__path__, prefix=f"{__name__}."), key=lambda module: module.name):
        import_module(module.name)

    return REGISTRY
