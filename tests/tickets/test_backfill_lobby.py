"""scripts/backfill_ticket_lobby.py：把測試版私人頻道依分類歸屬到大廳（P-01）。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from scripts.backfill_ticket_lobby import plan_backfill

GUILD = 1
OTHER_GUILD = 2


def lobby(cid: int, category: int | None, guild: int = GUILD, removed: bool = False):
    return SimpleNamespace(
        channel_id=cid,
        guild_id=guild,
        ticket_category_id=category,
        removed_at=datetime(2026, 1, 1, tzinfo=UTC) if removed else None,
    )


def ticket(cid: int, guild: int = GUILD, lobby_channel_id: int | None = None):
    return SimpleNamespace(channel_id=cid, guild_id=guild, lobby_channel_id=lobby_channel_id)


class TestPlanBackfill:
    def test_multiple_lobbies_same_category_stays_unassigned(self):
        assert plan_backfill([lobby(10, 100), lobby(11, 100)], [ticket(1)], {1: 100}) == {}

    def test_other_guild_lobby_not_matched(self):
        assert plan_backfill([lobby(10, 100, guild=OTHER_GUILD)], [ticket(1)], {1: 100}) == {}
