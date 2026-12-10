"""`reply_agent` 的 tools：每個模組提供 `TOOLS: list[Tool[ChatDeps]]`，由 `agent.py` 自動收集。

加 tool 一律在這裡新增模組，不改 `agent.py`。參數裡的 Discord ID 一律宣告為 `str`（Gemini 以 double 傳數字，snowflake 會失去精度）。
tool 模組直接 `from ..deps import ChatDeps`（Pydantic AI 建 `Tool` 時要解析參數型別），不 import `agent.py`。
"""
