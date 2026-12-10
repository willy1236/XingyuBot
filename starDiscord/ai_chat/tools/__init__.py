"""`reply_agent` 的 tools：每個模組提供 `TOOLS: list[Tool[ChatDeps]]`，由 `agent.py` 自動收集。

加 tool 一律在這裡新增模組，不改 `agent.py`。參數裡的 Discord ID 一律宣告為 `str`（Gemini 以 double 傳數字，snowflake 會失去精度）。
tool 模組直接 `from ..agent import ChatDeps`（Pydantic AI 建 `Tool` 時要解析參數型別）。
"""

# 先載入 agent：若先 import 某個 tool 模組，它 import agent 時 agent 會收集 tools，
# 而這個 tool 模組還沒執行到 `TOOLS = ...`，會被漏收。由套件先載入 agent，收集時每個 tool 模組都能完整載入。
from .. import agent as _agent  # noqa: F401, E402
