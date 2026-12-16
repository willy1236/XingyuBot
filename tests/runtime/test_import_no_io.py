"""啟動後 import 全部模組：不做 I/O、DeprecationWarning 仍被忽略、不載入 mwclient 與 mwrogue。

一個子 process 逐一 import，比每項各開一個快一個數量級；每一項的結果分開記，失敗訊息指出是哪一項。

- I/O：沒有資料庫設定、不連網路、不建立代理背後的真物件。
- DeprecationWarning：mwclient 在 import 時執行 warnings.simplefilter("always", DeprecationWarning)，
  會蓋過 bootstrap 的 ignore，twitchAPI 訂閱確認迴圈每 10ms 一次的 utcnow() 警告就會洗版 journal。
- mwclient／mwrogue：只能在用到時才載入，一般的 import 不能帶進來。

入口模組在 import 時各自呼叫 setup_runtime；先 import 入口、再 import 其餘模組，才是真實的啟動順序。
入口之後不能再 import 另一個入口，否則第二次 setup_runtime 會把 ignore 重新插到最前面而蓋掉問題，
所以每個入口一個子 process。
"""

from __future__ import annotations

import json

import pytest

from tests.runtime import harness as h

CHECKS = {
    "import": "import 失敗",
    "io": "import 時連線",
    "runtime": "import 時初始化了 runtime 或代理建立了真正的物件",
    "warnings": "DeprecationWarning 不再被忽略",
    "mwclient": "import 時載入了 mwclient 或 mwrogue",
}

_IMPORT_ALL = r"""
import importlib, json, pathlib, socket, sys, warnings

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
modules = [ENTRY]
for package in ("starlib", "starDiscord", "starServer"):
    for path in sorted((root / package).rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__main__":
            continue
        modules.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))

problems = {key: [] for key in ("import", "io", "runtime", "warnings", "mwclient")}
for module in modules:
    try:
        importlib.import_module(module)
    except BaseException as exc:
        problems["import"].append(f"{module}: {type(exc).__name__}: {exc}")

problems["io"] += attempts

from starlib import runtime
if runtime.is_initialized():
    problems["runtime"].append("import 不該初始化 runtime")
if runtime._state.objects:
    problems["runtime"].append(f"代理建立了真正的物件：{sorted(runtime._state.objects)}")

with warnings.catch_warnings(record=True) as caught:
    warnings.warn("probe", DeprecationWarning)
if caught:
    problems["warnings"].append(f"第一條 filter：{warnings.filters[0]}")

problems["mwclient"] += sorted(name for name in sys.modules if name.split(".")[0] in {"mwclient", "mwrogue"})[:5]

print("PROBLEMS " + json.dumps(problems, ensure_ascii=False))
print(f"imported {len(modules)} modules")
"""


@pytest.mark.parametrize("entry", ["main", "twitch_main"])
def test_importing_every_module_after_startup_does_no_io_keeps_warnings_ignored_and_skips_mwclient(entry):
    run = h.snippet(_IMPORT_ALL.replace("ENTRY", repr(entry)), h.child_env(None))

    line = next((line for line in run.output.splitlines() if line.startswith("PROBLEMS ")), None)
    assert line, f"子 process 沒有回報結果\n{run.tail()}"
    problems = json.loads(line.removeprefix("PROBLEMS "))
    failed = {CHECKS[key]: found for key, found in problems.items() if found}
    assert not failed, "\n".join(f"{name}：{found}" for name, found in failed.items())
