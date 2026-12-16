"""私人頻道的共用規則（starlib/tickets.py）：前綴、預設內容、權限覆寫、套用管理身分組。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest

from starlib.tickets import (
    apply_manager_role_changes,
    build_ticket_overwrites,
    locked_overwrite,
    normalize_prefix,
    open_overwrite,
)

CLOSED = datetime(2026, 1, 1, tzinfo=UTC)


class TestPrefix:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Report Case", "report-case"),
            ("a!@#b", "ab"),
            ("--x--y--", "x-y"),
        ],
    )
    def test_normalize(self, raw, expected):
        assert normalize_prefix(raw) == expected


class Member:
    def __init__(self, uid: int):
        self.id = uid


class FakeRole:
    def __init__(self, rid: int):
        self.id = rid


class FakeChannel:
    def __init__(self, cid: int, **perms):
        self.id = cid
        self.perms = perms
        self.calls: list[tuple[int, object, str | None]] = []
        self.error: Exception | None = None

    def permissions_for(self, _member):
        return SimpleNamespace(**self.perms)

    async def set_permissions(self, role, *, overwrite, reason=None):
        if self.error is not None:
            raise self.error
        self.calls.append((role.id, overwrite, reason))


class FakeGuild:
    def __init__(self, roles=(), channels=()):
        self.me = Member(1)
        self.default_role = FakeRole(0)
        self._roles = {r.id: r for r in roles}
        self._channels = {c.id: c for c in channels}

    def get_role(self, rid):
        return self._roles.get(rid)

    def get_channel(self, cid):
        return self._channels.get(cid)


def ticket(cid: int, *, closed=False, saved: dict | None = None):
    return SimpleNamespace(
        channel_id=cid,
        closed_at=CLOSED if closed else None,
        locked_overwrites_json=None if saved is None else json.dumps(saved),
    )


class FakeCategory:
    def __init__(self, guild, overwrites):
        self.guild = guild
        self.overwrites = overwrites


class TestBuildOverwrites:
    def test_category_overwrites_not_mutated(self):
        guild = FakeGuild()
        original = {FakeRole(20): discord.PermissionOverwrite(view_channel=True)}
        category = FakeCategory(guild, original)
        build_ticket_overwrites(category, SimpleNamespace(manager_role_ids=[]), Member(7), Member(1))  # pyright: ignore[reportArgumentType]
        assert len(original) == 1


class TestApplyManagerRoleChanges:
    def test_added_open_and_locked(self):
        role = FakeRole(10)
        open_ch, locked_ch, legacy_ch = FakeChannel(1), FakeChannel(2), FakeChannel(3)
        guild = FakeGuild(roles=[role], channels=[open_ch, locked_ch, legacy_ch])
        tickets = [ticket(1), ticket(2, closed=True, saved={"member:7": True}), ticket(3, closed=True)]

        failures, updates = asyncio.run(apply_manager_role_changes(guild, tickets, [10], [], "原因"))

        assert failures == []
        assert open_ch.calls == [(10, open_overwrite(), "原因")]
        assert locked_ch.calls == [(10, locked_overwrite(), "原因")]
        assert legacy_ch.calls == [(10, locked_overwrite(), "原因")]
        # 有保存值的鎖定頻道記下新身分組，重開後才能發言；沒有保存值的（測試版資料）不動
        assert json.loads(updates[2]) == {"member:7": True, "role:10": True}
        assert 3 not in updates
        assert 1 not in updates

    def test_removed_deletes_overwrite_and_saved_key(self):
        role = FakeRole(10)
        ch = FakeChannel(2)
        guild = FakeGuild(roles=[role], channels=[ch])
        tickets = [ticket(2, closed=True, saved={"role:10": True, "role:20": True})]

        failures, updates = asyncio.run(apply_manager_role_changes(guild, tickets, [], [10], "原因"))

        assert failures == []
        assert ch.calls == [(10, None, "原因")]
        assert json.loads(updates[2]) == {"role:20": True}
