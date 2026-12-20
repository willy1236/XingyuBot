"""把 bot 掛到 `starlib.sclient.bot`：cog 載入與 on_ready 會從那裡取用，要在它們執行之前掛上。"""

from __future__ import annotations


def register_bot(bot) -> None:
    from starlib import sclient

    sclient.bot = bot
