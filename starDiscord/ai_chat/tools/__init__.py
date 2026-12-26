"""`reply_agent` 的 tools：每個模組提供 `TOOLS: list[Tool[ChatDeps]]`，由 `agent.py` 自動收集。

加 tool 一律在這裡新增模組，不改 `agent.py`。參數裡的 Discord ID 一律宣告為 `str`（Gemini 以 double 傳數字，snowflake 會失去精度）。
tool 模組直接 `from ..deps import ChatDeps`（Pydantic AI 建 `Tool` 時要解析參數型別），不 import `agent.py`。
"""

from .mcserver import MCSERVER_RULES, NO_MCSERVER_RULE, serves_mcserver

#: 用對話改設定時給模型的規則。跟 propose 系列 tool 同版本，不放在不進 repo 的 persona.md
SETTING_RULES = "\n".join(
    [
        "# 修改伺服器設定",
        "",
        "- 成員要你修改這個伺服器的設定時，一律用名稱以 propose 開頭的工具提出變更；"
        "變更要等提出的人按下提案上的「確認」才會生效，不要說已經改好了。",
        "- 不確定要改成什麼時，先問清楚，不要猜著提出。",
        "- 成員一次要改多項時，在同一次回應裡一起呼叫工具，每項一個呼叫，不要一次只提一項。",
        "- 工具回覆發話者沒有某項權限時，告訴對方這項變更需要那個權限（例如 Manage Server），不要換個方式再提一次。",
        "- 工具因為其他原因沒有加入提案時，照工具給的原因向對方說明。",
    ]
)


def rules(guild_id: int) -> list[str]:
    """這個伺服器拿得到的工具附帶的使用規則。"""
    return [SETTING_RULES, MCSERVER_RULES if serves_mcserver(guild_id) else NO_MCSERVER_RULE]
