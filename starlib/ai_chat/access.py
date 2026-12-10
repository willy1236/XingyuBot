"""AI 對話的開放範圍：伺服器開關（A-02）、頻道開關與封鎖（A-03）。

讀取的函式只看記憶體，可直接在 bot loop 呼叫；寫入與 `load()` 會查 DB，要放 thread。
"""

from __future__ import annotations

from sqlmodel import col, select

from starlib.database import AIGuild, sqldb
from starlib.utils import nowtz

_enabled_guilds: set[int] = set()


def load() -> None:
    """bot ready 時從 DB 載入開放的伺服器。"""
    global _enabled_guilds
    rows = sqldb.session.exec(select(AIGuild.guild_id).where(col(AIGuild.enabled))).all()
    _enabled_guilds = set(rows)


def guild_enabled(guild_id: int) -> bool:
    return guild_id in _enabled_guilds


def set_guild_enabled(guild_id: int, enabled: bool) -> None:
    """寫 DB 後更新記憶體；沒有列時新增。"""
    global _enabled_guilds
    try:
        sqldb.session.merge(AIGuild(guild_id=guild_id, enabled=enabled, updated_at=nowtz()))
        sqldb.session.commit()
    except Exception:
        sqldb.session.rollback()
        raise
    # 在 worker thread 寫、在 bot loop 讀：整個集合換新，不原地修改
    _enabled_guilds = _enabled_guilds | {guild_id} if enabled else _enabled_guilds - {guild_id}


def channel_enabled(channel_id: int) -> bool:
    """A-03 實作；thread 傳父頻道 ID。"""
    return True


def user_blocked(user_id: int) -> bool:
    """A-03 實作。"""
    return False
