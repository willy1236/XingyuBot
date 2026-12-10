"""A-18：`starDiscord/ai_chat/` 只經 `starlib/mcserver.py` 呼叫 MCSM，不直接碰 `mcsm_api` 或 `starlib.providers.general`。

`starlib.mcserver` 負責錯誤分類與去掉帶 apikey 的網址；繞過它就可能把 key 送進回覆或 log。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AI_CHAT = ROOT / "starDiscord" / "ai_chat"


def offenders(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.startswith("starlib.providers.general")]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.startswith("starlib.providers.general") or (
                module == "starlib.providers" and any(a.name == "general" for a in node.names)
            ):
                found.append(module)
            found += [f"{module}.{a.name}" for a in node.names if a.name == "mcsm_api"]
        elif isinstance(node, ast.Name) and node.id == "mcsm_api":
            found.append("mcsm_api")
        elif isinstance(node, ast.Attribute) and node.attr == "mcsm_api":
            found.append("*.mcsm_api")
    return [f"{path.relative_to(ROOT)}: {name}" for name in found]


def test_ai_chat_does_not_touch_mcsm_api_directly():
    files = sorted(AI_CHAT.rglob("*.py"))
    assert (AI_CHAT / "tools" / "mcserver.py") in files, "A-18 的 tool 模組要在 starDiscord/ai_chat/tools/mcserver.py"
    problems = [p for f in files for p in offenders(f)]
    assert problems == []
