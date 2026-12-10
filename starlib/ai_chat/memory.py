"""成員記憶（A-08 實作）；A-02 是沒有記憶的預設。"""

from __future__ import annotations


def context_for(speaker_id: int, guild_id: int, *, proactive: bool) -> str | None:
    """要放進 system prompt 的記憶；查 DB。"""
    return None


async def extract(speaker_id: int, guild_id: int, text: str, replied_bot_text: str | None) -> bool:
    """從觸發訊息抽取記憶，回傳這次是否寫入了新記憶。"""
    return False
