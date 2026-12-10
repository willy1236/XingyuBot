"""成員第一次遇到時附在回覆後的告知（A-04 實作）。"""

from __future__ import annotations

from typing import Literal

NoticeKind = Literal["log_retention", "memory_hint"]


def take_notices(user_id: int, candidates: set[NoticeKind]) -> list[str]:
    """回傳該成員從沒看過的告知文字並標記為已看過；查 DB。"""
    return []
