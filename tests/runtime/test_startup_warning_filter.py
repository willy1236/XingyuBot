"""啟動初始化後，DeprecationWarning 仍被忽略；mwclient 不會被一般的 import 載入。

mwclient 在 import 時執行 warnings.simplefilter("always", DeprecationWarning)，會蓋過 bootstrap 的 ignore，
twitchAPI 訂閱確認迴圈每 10ms 一次的 utcnow() 警告就會洗版 journal。
"""

from __future__ import annotations

import pytest

from tests.runtime import harness as h

# 入口模組在 import 時各自呼叫 setup_runtime；先 import 入口，再 import 其餘模組，才是真實的啟動順序。
# 入口之後不能再 import 另一個入口，否則第二次 setup_runtime 會把 ignore 重新插到最前面而蓋掉問題。
_IMPORT_ALL = r"""
import importlib, pathlib, sys, warnings

root = pathlib.Path.cwd()
modules = [ENTRY]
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
assert not failures, "import 失敗：\n" + "\n".join(failures)
"""

_WARNING_STILL_IGNORED = (
    _IMPORT_ALL
    + r"""
with warnings.catch_warnings(record=True) as caught:
    warnings.warn("probe", DeprecationWarning)
assert not caught, f"import 後 DeprecationWarning 不再被忽略，第一條 filter：{warnings.filters[0]}"
print("still ignored")
"""
)

_MWCLIENT_ABSENT = (
    _IMPORT_ALL
    + r"""
loaded = sorted(name for name in sys.modules if name.split(".")[0] in {"mwclient", "mwrogue"})
assert not loaded, f"import 時載入了 {loaded[:5]}"
print("no mwclient")
"""
)


@pytest.mark.parametrize("entry", ["main", "twitch_main"])
def test_deprecation_warning_is_still_ignored_after_startup_and_importing_every_module(entry):
    run = h.snippet(_WARNING_STILL_IGNORED.replace("ENTRY", repr(entry)), h.child_env(None))
    assert "still ignored" in run.output


@pytest.mark.parametrize("entry", ["main", "twitch_main"])
def test_importing_every_module_does_not_load_mwclient_or_mwrogue(entry):
    run = h.snippet(_MWCLIENT_ABSENT.replace("ENTRY", repr(entry)), h.child_env(None))
    assert "no mwclient" in run.output
