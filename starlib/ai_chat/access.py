"""AI 對話的開放範圍：伺服器開關（A-02）、頻道開關與封鎖（A-03）。

讀取的函式只看記憶體，可直接在 bot loop 呼叫；寫入與 `load()`、`list_blocked()` 會查 DB，要放 thread。
記憶體集合在 worker thread 寫、在 bot loop 讀，一律整個換新（新的 frozenset），不原地修改。
寫入與 `load()` 全程持有 `_lock`：記憶體的更新順序與 DB commit 一致。
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from sqlalchemy import delete
from sqlmodel import col, select

from starlib.database import AIBlockedUser, AIChannelDisabled, AIGuild, sqldb
from starlib.utils import nowtz

_enabled_guilds: frozenset[int] = frozenset()
_disabled_channels: frozenset[int] = frozenset()
_blocked_users: frozenset[int] = frozenset()
_lock = threading.Lock()


def load() -> None:
    """bot ready 時從 DB 載入開放的伺服器、關閉的頻道與封鎖的使用者。"""
    global _enabled_guilds, _disabled_channels, _blocked_users
    session = sqldb.session
    with _lock:
        enabled = frozenset(session.exec(select(AIGuild.guild_id).where(col(AIGuild.enabled))).all())
        disabled = frozenset(session.exec(select(AIChannelDisabled.channel_id)).all())
        blocked = frozenset(session.exec(select(AIBlockedUser.user_id)).all())
        # 三個都讀到才換：只換到一部分時，開放的伺服器會配上空的封鎖清單
        _enabled_guilds, _disabled_channels, _blocked_users = enabled, disabled, blocked


def guild_enabled(guild_id: int) -> bool:
    return guild_id in _enabled_guilds


def channel_enabled(channel_id: int) -> bool:
    """thread 傳父頻道 ID。"""
    return channel_id not in _disabled_channels


def user_blocked(user_id: int) -> bool:
    return user_id in _blocked_users


def _write(fn: Callable[[], object]) -> None:
    try:
        fn()
        sqldb.session.commit()
    except Exception:
        sqldb.session.rollback()
        raise


def set_guild_enabled(guild_id: int, enabled: bool) -> None:
    """寫 DB 後更新記憶體；沒有列時新增。"""
    global _enabled_guilds
    with _lock:
        _write(lambda: sqldb.session.merge(AIGuild(guild_id=guild_id, enabled=enabled, updated_at=nowtz())))
        _enabled_guilds = _enabled_guilds | {guild_id} if enabled else _enabled_guilds - {guild_id}


def set_channel_enabled(guild_id: int, channel_id: int, enabled: bool) -> None:
    """關閉時新增一列（已關閉則不變），開啟時刪列；寫 DB 後更新記憶體。"""
    global _disabled_channels

    def write() -> None:
        session = sqldb.session
        if enabled:
            session.execute(delete(AIChannelDisabled).where(col(AIChannelDisabled.channel_id) == channel_id))
        elif session.get(AIChannelDisabled, channel_id) is None:
            session.add(AIChannelDisabled(channel_id=channel_id, guild_id=guild_id, disabled_at=nowtz()))

    with _lock:
        _write(write)
        _disabled_channels = _disabled_channels - {channel_id} if enabled else _disabled_channels | {channel_id}


def set_blocked(user_id: int, blocked: bool, note: str | None = None) -> None:
    """封鎖時新增；已封鎖則只更新 note、保留原本的 blocked_at。解除時刪列（未封鎖也不報錯）。"""
    global _blocked_users

    def write() -> None:
        session = sqldb.session
        if not blocked:
            session.execute(delete(AIBlockedUser).where(col(AIBlockedUser.user_id) == user_id))
        elif (row := session.get(AIBlockedUser, user_id)) is None:
            session.add(AIBlockedUser(user_id=user_id, blocked_at=nowtz(), note=note))
        else:
            row.note = note

    with _lock:
        _write(write)
        _blocked_users = _blocked_users | {user_id} if blocked else _blocked_users - {user_id}


def list_blocked() -> list[AIBlockedUser]:
    """封鎖清單，新封鎖的在前。"""
    stmt = select(AIBlockedUser).order_by(col(AIBlockedUser.blocked_at).desc(), col(AIBlockedUser.user_id))
    return list(sqldb.session.exec(stmt).all())
