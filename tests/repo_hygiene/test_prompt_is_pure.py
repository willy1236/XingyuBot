"""提示組合只把給它的資料排成文字：不能 import 資料庫或成員資料的查詢。"""

import ast
import sys
from pathlib import Path

PROMPT = Path(__file__).resolve().parents[2] / "starlib/ai_chat/prompt.py"
#: 標準函式庫以外只准不碰 DB 的型別模組
ALLOWED = {"starlib.ai_chat.style"}


def test_prompt_imports_nothing_that_can_query():
    imported = set()
    for node in ast.walk(ast.parse(PROMPT.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))

    assert {name for name in imported - ALLOWED if name.split(".")[0] not in sys.stdlib_module_names} == set()
