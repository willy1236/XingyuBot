"""A-07 實作細節：tool 的收集順序、改設定規則在 instructions 裡、截止計時自己觸發失效、已存在種類的中文名稱。"""

from __future__ import annotations

import importlib
import sys

from tests.ai_chat.test_proposal import Harness, fake_change, proposal_rows, scene  # noqa: F401  fixture


def test_tool_registered_even_when_tool_module_is_imported_first(monkeypatch):
    """tool 模組先被 import 時，`agent.py` 收集 tools 不能拿到半成品模組。結束時 monkeypatch 還原原本的模組。"""
    import starDiscord.ai_chat as package
    import starDiscord.ai_chat.agent
    import starDiscord.ai_chat.tools as tools_package
    import starDiscord.ai_chat.tools.persona  # noqa: F401  先載入，monkeypatch 才有原本的模組可還原

    for name in ("starDiscord.ai_chat.agent", "starDiscord.ai_chat.tools.persona"):
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delattr(package, "agent")
    monkeypatch.delattr(tools_package, "persona")

    importlib.import_module("starDiscord.ai_chat.tools.persona")
    agent = importlib.import_module("starDiscord.ai_chat.agent")

    assert "propose_persona" in agent.reply_agent._function_toolset.tools
