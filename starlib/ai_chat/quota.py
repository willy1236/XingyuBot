"""用量上限與 rate limit（A-06 實作）；A-02 是不限制的預設。"""

from __future__ import annotations

from typing import Literal


def load() -> None:
    """bot ready 時載入上限設定。"""


def check(guild_id: int, user_id: int) -> Literal["ok", "limited"]:
    """讀記憶體。"""
    return "ok"


def check_guild(guild_id: int) -> Literal["ok", "limited"]:
    """讀記憶體；給主動插話用。"""
    return "ok"


def record(guild_id: int, user_id: int | None, tokens: int, *, count_call: bool) -> None:
    """寫 DB；`count_call` 為真時呼叫次數加一（主回覆與主動插話傳 True，記憶抽取傳 False）。"""
