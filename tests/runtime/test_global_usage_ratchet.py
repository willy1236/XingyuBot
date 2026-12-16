"""全域取用（`sqldb`、`sclient`、`starlib.instance` 的 client）總次數的 ratchet：只能降，不能升。

基準在 `global_usage_baseline.txt`，只記總次數。降低時把它改成測試訊息給的實際值；
不要為了讓測試過而調高，要新增取用就改成把物件當參數傳入。
"""

from __future__ import annotations

import ast
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("global_usage_baseline.txt")
SCANNED = ("starlib", "starDiscord", "starServer", "main.py", "twitch_main.py", "scripts", "e2e")


def _instance_clients() -> frozenset[str]:
    """`starlib/instance.py` 以 `name = lazy(...)` 登記的名稱，不另外維護一份清單。"""
    tree = ast.parse((ROOT / "starlib" / "instance.py").read_text(encoding="utf-8"))
    return frozenset(
        node.targets[0].id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "id", None) == "lazy"
    )


def count_usages(source: str, names: frozenset[str]) -> Counter[str]:
    """計入 Load 的 `Name`（sqldb、sclient、client 名稱）與屬性名為 `sqldb` 的 `Attribute`；import 不計。"""
    tracked = names | {"sqldb", "sclient"}
    counts: Counter[str] = Counter()
    swallowed: set[int] = set()
    nodes = list(ast.walk(ast.parse(source)))
    for node in nodes:
        if isinstance(node, ast.Attribute) and node.attr == "sqldb":
            counts["sqldb"] += 1
            # `sclient.sqldb` 只算一次 sqldb
            if isinstance(node.value, ast.Name) and node.value.id == "sclient":
                swallowed.add(id(node.value))
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in tracked:
            if id(node) not in swallowed:
                counts[node.id] += 1
    return counts


def _scan() -> Counter[str]:
    names = _instance_clients()
    counts: Counter[str] = Counter()
    for entry in SCANNED:
        path = ROOT / entry
        for file in [path] if path.is_file() else sorted(path.rglob("*.py")):
            counts += count_usages(file.read_text(encoding="utf-8"), names)
    return counts


def test_moving_a_function_to_another_file_keeps_the_count_but_a_new_usage_raises_it():
    names = frozenset({"tw_api"})
    original = "def f():\n    return sqldb.get(1) + sclient.sqldb.get(2) + tw_api.x\n"
    moved = "from starlib import sqldb, sclient, tw_api\n\n" + original

    assert count_usages(original, names) == count_usages(moved, names) == {"sqldb": 2, "tw_api": 1}
    assert sum(count_usages(original + "x = self.sqldb\n", names).values()) == 4


def test_total_global_usage_equals_the_baseline():
    counts = _scan()
    total = sum(counts.values())
    baseline = int(BASELINE.read_text(encoding="utf-8"))
    breakdown = ", ".join(f"{name}={n}" for name, n in sorted(counts.items()))
    if total > baseline:
        pytest.fail(f"全域取用 {total} 超過基準 {baseline}：新程式請把物件當參數傳入（{breakdown}）")
    if total < baseline:
        pytest.fail(f"全域取用降到 {total}，低於基準 {baseline}：請把 {BASELINE.name} 改成 {total}（{breakdown}）")


def test_baseline_is_not_raised_above_the_committed_one():
    relative = BASELINE.relative_to(ROOT).as_posix()
    try:
        shown = subprocess.run(
            ["git", "show", f"HEAD:{relative}"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
        )
    except OSError:
        pytest.skip("git 不可用，略過基準調高的檢查")
    if shown.returncode != 0:
        pytest.skip(f"git 取不到 HEAD 的 {relative}（尚未提交或不在 git 倉庫），略過基準調高的檢查")
    committed, current = int(shown.stdout), int(BASELINE.read_text(encoding="utf-8"))
    assert current <= committed, f"基準從 {committed} 調高到 {current}：基準只能降，新增取用請改成參數傳入"
