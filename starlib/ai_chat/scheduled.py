"""定時通知頻道（天氣預報、Apex 地圖輪替）的判斷；AI 在這些頻道不回應，A-16 與 `/ai channels` 共用。"""

from __future__ import annotations

from sqlmodel import select

from starlib.database import NotifyChannel, sqldb
from starlib.database.postgresql.cache import TTLCache
from starlib.notify_fields import channel_spec

_cache: TTLCache[frozenset[int]] = TTLCache(ttl=60)


def is_scheduled_channel(guild_id: int, channel_id: int) -> bool:
    """以伺服器為單位快取 60 秒；沒命中時查 DB，要放 thread 呼叫。thread 傳父頻道 ID。"""
    channels = _cache.get(guild_id, None)
    if not isinstance(channels, frozenset):
        channels = _load(guild_id)
        _cache.set(guild_id, channels)
    return channel_id in channels


def _load(guild_id: int) -> frozenset[int]:
    stmt = select(NotifyChannel.notify_type, NotifyChannel.channel_id).where(NotifyChannel.guild_id == guild_id)
    rows = sqldb.session.exec(stmt).all()
    return frozenset(
        channel_id for notify_type, channel_id in rows if (spec := channel_spec(notify_type)) and spec.scheduled
    )
