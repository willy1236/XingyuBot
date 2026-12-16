"""import 任何模組都不做 I/O：沒有資料庫設定、不連網路、不建立代理背後的真物件。"""

from __future__ import annotations

from tests.runtime import harness as h

# 一個子 process 逐一 import，比每個模組各開一個快一個數量級；任何一個失敗都列出來，不在第一個就停
_IMPORT_ALL = r"""
import importlib, pathlib, socket

attempts = []

def blocked(name):
    def fail(*args, **kwargs):
        attempts.append(f"{name}{args[:2]!r}")
        raise AssertionError(f"import 時嘗試 {name}")
    return fail

for name in ("connect", "connect_ex"):
    setattr(socket.socket, name, blocked("socket." + name))
socket.create_connection = blocked("socket.create_connection")
socket.getaddrinfo = blocked("socket.getaddrinfo")

root = pathlib.Path.cwd()
modules = ["main", "twitch_main"]
for package in ("starlib", "starDiscord", "starServer"):
    for path in sorted((root / package).rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__main__":
            continue
        modules.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))

failures = []
for module in modules:
    try:
        importlib.import_module(module)
    except BaseException as exc:
        failures.append(f"{module}: {type(exc).__name__}: {exc}")

from starlib import runtime
state = runtime._state
assert not failures, "import 失敗：\n" + "\n".join(failures)
assert not attempts, "import 時連線：" + ", ".join(attempts)
assert not runtime.is_initialized(), "import 不該初始化 runtime"
assert not state.objects, f"import 時代理建立了真正的物件：{sorted(state.objects)}"
print(f"imported {len(modules)} modules")
"""


def test_importing_every_module_without_database_settings_connects_to_nothing_and_builds_no_proxy_target():
    run = h.snippet(_IMPORT_ALL, h.child_env(None))
    assert "imported" in run.output
