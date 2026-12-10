"""A-18：提案框架的擴充——`ChangeItem.slow`（耗時項目最後套用、先寫回其他結果）、`after_key`（前一項成功才執行）、
`mcserver_operator` 權限（`has_permission`）。

變更項目用測試自己的 `ChangeItem` 子類別；`slow` 是類別屬性（`ClassVar[bool]`），子類別覆寫成 True。
`ai_proposal` 照 A-07 的測試走真的測試資料庫，先插入一筆 `pending`，結束時以伺服器 ID 刪除。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from functools import cache
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy import text

from starlib import sqldb as real_sqldb
from starlib.database import PrivilegeLevel
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    call_rendered_text,
    delete_rows_if_table,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
)

MC_PERMISSION_NAME = "Manage Channels 或 Level2"


@cache
def change_classes():
    from starDiscord.ai_chat.proposal import ChangeItem

    @dataclass(frozen=True)
    class Fast(ChangeItem):
        key: str = "fast"
        label: str = "人格微調"
        before: str | None = "舊"
        after: str | None = "新"
        notes: tuple[str, ...] = ()
        permission: str = "manage_guild"
        error: BaseException | None = field(default=None, compare=False)
        result_note: str | None = None
        log: list = field(default_factory=list, compare=False)
        #: 套用當下 message.edit 已被呼叫幾次（用來判斷中途結果是否先寫回）
        edits_seen: list = field(default_factory=list, compare=False)
        message: object = field(default=None, compare=False)

        async def apply(self, guild):
            self.log.append(self.key)
            if self.message is not None:
                self.edits_seen.append(self.message.edit.await_count)
            if self.error is not None:
                raise self.error
            return self.result_note

        def render_current(self, current):
            return "（無）" if current is None else str(current.get("value"))

    @dataclass(frozen=True)
    class Slow(Fast):
        slow: ClassVar[bool] = True
        key: str = "slow"
        label: str = "Minecraft 伺服器 生存服"
        before: str | None = "離線"
        after: str | None = "運行"
        permission: str = "mcserver_operator"

    return Fast, Slow


def fast(**kw):
    return change_classes()[0](**kw)


def slow(**kw):
    return change_classes()[1](**kw)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def scene(privileges):
    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, "改設定", mentions=[bot.user])
    yield SimpleNamespace(
        bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger, privileges=privileges
    )
    delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_proposal", "guild_id = :g", {"g": guild.id})


def make_ctx(scene):
    from starDiscord.ai_chat.deps import ChatDeps

    return SimpleNamespace(
        deps=ChatDeps(
            bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
        )
    )


class Harness:
    def __init__(self, scene, items):
        self.scene = scene
        self.items = items
        self.message = MagicMock(spec=discord.Message)
        self.message.id = next_id()
        self.message.edit = AsyncMock()
        with real_sqldb.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO ai_chat.ai_proposal (created_at, guild_id, channel_id, user_id, message_id, items, status) "
                    "VALUES (:at, :g, :c, :u, :m, CAST(:items AS jsonb), 'pending')"
                ),
                {
                    "at": nowtz(),
                    "g": scene.guild.id,
                    "c": scene.channel.id,
                    "u": scene.speaker.id,
                    "m": self.message.id,
                    "items": json.dumps(
                        [
                            {"key": i.key, "label": i.label, "before": i.before, "after": i.after, "result": None}
                            for i in items
                        ],
                        ensure_ascii=False,
                    ),
                },
            )

    def confirm(self):
        from starDiscord.ai_chat.proposal import ProposalView

        async def go():
            view = ProposalView(user_id=self.scene.speaker.id, guild=self.scene.guild, items=list(self.items))
            view.message = self.message
            [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
            it = make_interaction(self.scene.speaker, self.message)
            await button.callback(it)
            return it

        return run(go())

    def edits(self) -> list[str]:
        return [call_rendered_text(c) for c in self.message.edit.await_args_list]

    def row(self):
        with real_sqldb.engine.connect() as conn:
            return (
                conn.execute(text("SELECT * FROM ai_chat.ai_proposal WHERE message_id = :m"), {"m": self.message.id})
                .mappings()
                .one()
            )


def line_of(rendered: str, label: str) -> str:
    lines = [line for line in rendered.splitlines() if label in line]
    assert len(lines) == 1, rendered
    return lines[0]


def block_of(rendered: str, label: str) -> str:
    """該項的那一行加上底下的小字（`-# `）。"""
    lines = rendered.splitlines()
    [start] = [i for i, line in enumerate(lines) if label in line]
    end = start + 1
    while end < len(lines) and lines[end].startswith("-# "):
        end += 1
    return "\n".join(lines[start:end])


# ── ChangeItem 介面 ───────────────────────────────────────


class TestChangeItemInterface:
    def test_slow_defaults_false_and_after_key_defaults_none(self):
        item = fast()
        assert item.slow is False
        assert item.after_key is None

    def test_slow_subclass(self):
        assert slow().slow is True


# ── 權限 ─────────────────────────────────────────────────


class TestMcserverOperatorPermission:
    def test_permission_name(self):
        from starDiscord.ai_chat.proposal import PERMISSION_NAMES, permission_denied

        assert PERMISSION_NAMES["mcserver_operator"] == MC_PERMISSION_NAME
        assert MC_PERMISSION_NAME in permission_denied("mcserver_operator")

    @pytest.mark.parametrize(
        ("manage_channels", "level", "expected"),
        [
            (True, PrivilegeLevel.User, True),
            (False, PrivilegeLevel.Level2, True),
            (False, PrivilegeLevel.Level3, True),
            (False, PrivilegeLevel.Level1, False),
            (False, PrivilegeLevel.User, False),
        ],
    )
    def test_has_permission(self, scene, manage_channels, level, expected):
        from starDiscord.ai_chat.proposal import has_permission

        scene.speaker.guild_permissions = discord.Permissions(manage_channels=manage_channels)
        scene.privileges.levels[scene.speaker.id] = level

        assert run(has_permission(scene.speaker, "mcserver_operator")) is expected

    def test_other_permissions_still_guild_level(self, scene):
        from starDiscord.ai_chat.proposal import has_permission

        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)
        scene.privileges.levels[scene.speaker.id] = PrivilegeLevel.Level3

        assert run(has_permission(scene.speaker, "manage_guild")) is False
        assert run(has_permission(scene.speaker, "manage_channels")) is True
        assert run(has_permission(None, "mcserver_operator")) is False

    def test_propose_checks_mcserver_operator(self, scene):
        from starDiscord.ai_chat.proposal import propose

        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)
        ctx = make_ctx(scene)

        reply = run(propose(ctx, slow()))

        assert MC_PERMISSION_NAME in reply
        assert ctx.deps.proposal == []

        scene.privileges.levels[scene.speaker.id] = PrivilegeLevel.Level2
        run(propose(ctx, slow()))
        assert len(ctx.deps.proposal) == 1

    def test_confirm_rechecks_mcserver_operator(self, scene):
        item = slow()
        h = Harness(scene, [item])
        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)

        h.confirm()

        assert item.log == []
        assert "權限不足" in block_of(h.edits()[-1], item.label)


# ── after_key ────────────────────────────────────────────


class TestAfterKey:
    def test_runs_after_previous_succeeds(self, scene):
        log: list = []
        first = fast(key="a", label="第一項", after="甲", log=log)
        second = fast(key="b", label="第二項", after_key="a", log=log)
        h = Harness(scene, [first, second])

        h.confirm()

        assert log == ["a", "b"]
        assert [i["result"] for i in h.row()["items"]] == ["ok", "ok"]

    def test_previous_failed_skips_without_apply(self, scene):
        from starDiscord.setting_changes.errors import SettingError

        log: list = []
        first = fast(key="a", label="第一項", after="甲", log=log, error=SettingError("invalid_request", None, "壞了"))
        second = fast(key="b", label="第二項", after_key="a", log=log)
        h = Harness(scene, [first, second])

        h.confirm()

        expected = "前一項（第一項：甲）沒有完成，這項沒有執行"
        assert log == ["a"]
        assert expected in block_of(h.edits()[-1], "第二項")
        assert line_of(h.edits()[-1], "第二項").startswith("❌")
        assert [i["result"] for i in h.row()["items"]] == ["壞了", expected]

    def test_previous_denied_skips_and_does_not_check_permission(self, scene):
        """前一項因權限不足沒套用，後一項標前一項沒有完成，而不是權限不足。"""
        log: list = []
        first = fast(key="a", label="第一項", after="甲", permission="manage_guild", log=log)
        second = fast(key="b", label="第二項", after_key="a", permission="manage_guild", log=log)
        h = Harness(scene, [first, second])
        scene.speaker.guild_permissions = discord.Permissions.none()

        h.confirm()

        assert log == []
        assert [i["result"] for i in h.row()["items"]] == ["權限不足", "前一項（第一項：甲）沒有完成，這項沒有執行"]

    def test_chain_of_three_stops_at_first_failure(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        log: list = []
        stop = slow(
            key="s", label="Minecraft 伺服器 生存服", after="離線", log=log, error=SettingConflict({"value": "離線"})
        )
        update = slow(key="u", label="Minecraft 伺服器 生存服", after="更新", after_key="s", log=log)
        start = slow(key="t", label="Minecraft 伺服器 生存服", after="運行", after_key="u", log=log)
        h = Harness(scene, [stop, update, start])

        h.confirm()

        assert log == ["s"]
        results = [i["result"] for i in h.row()["items"]]
        assert results[1] == "前一項（Minecraft 伺服器 生存服：離線）沒有完成，這項沒有執行"
        assert results[2] == "前一項（Minecraft 伺服器 生存服：更新）沒有完成，這項沒有執行"

    def test_success_with_note_counts_as_done(self, scene):
        log: list = []
        first = fast(key="a", after="甲", log=log, result_note="附註")
        second = fast(key="b", after_key="a", log=log)
        h = Harness(scene, [first, second])

        h.confirm()

        assert log == ["a", "b"]


# ── slow ─────────────────────────────────────────────────


class TestSlowItems:
    def test_slow_items_apply_last_in_proposal_order(self, scene):
        log: list = []
        items = [
            slow(key="s1", label="Minecraft 伺服器 一", log=log),
            fast(key="f1", label="快一", log=log),
            slow(key="s2", label="Minecraft 伺服器 二", log=log),
            fast(key="f2", label="快二", log=log),
        ]
        h = Harness(scene, items)

        h.confirm()

        assert log == ["f1", "f2", "s1", "s2"]
        row = h.row()
        assert [i["key"] for i in row["items"]] == ["s1", "f1", "s2", "f2"], "紀錄維持提案順序"
        assert row["status"] == "applied"

    def test_other_results_are_written_back_before_slow_items(self, scene):
        persona = fast(key="persona", label="AI 人格微調")
        mc = slow(key="mc", label="Minecraft 伺服器 生存服")
        h = Harness(scene, [persona, mc])
        object.__setattr__(mc, "message", h.message)

        it = h.confirm()

        assert "套用中" in call_rendered_text(it.response.edit_message.await_args)
        assert mc.edits_seen == [1], "slow 項目開始前要先寫回一次"
        middle = h.edits()[0]
        assert line_of(middle, "AI 人格微調").startswith("✅")
        assert "⏳ 套用中" in block_of(middle, "Minecraft 伺服器 生存服")
        assert "套用中…" in middle
        final = h.edits()[-1]
        assert line_of(final, "AI 人格微調").startswith("✅")
        assert line_of(final, "Minecraft 伺服器 生存服").startswith("✅")
        assert "已套用" in final

    def test_written_back_after_each_slow_item(self, scene):
        a = slow(key="a", label="Minecraft 伺服器 一")
        b = slow(key="b", label="Minecraft 伺服器 二")
        h = Harness(scene, [fast(key="f"), a, b])
        object.__setattr__(b, "message", h.message)

        h.confirm()

        assert b.edits_seen == [2], "第一個 slow 完成後寫回一次，再開始下一個"
        assert h.message.edit.await_count == 3
        second = h.edits()[1]
        assert line_of(second, "Minecraft 伺服器 一").startswith("✅")
        assert "⏳ 套用中" in block_of(second, "Minecraft 伺服器 二")

    def test_proposal_record_is_written_after_slow_items(self, scene):
        """slow 項目套用中時 `ai_proposal` 還是 pending，全部完成才寫 applied。"""
        seen: list = []
        h = Harness(scene, [fast(key="f")])

        @dataclass(frozen=True)
        class Probe(change_classes()[1]):
            async def apply(self, guild):
                seen.append(h.row()["status"])
                return None

        h.items.append(Probe(key="p"))

        h.confirm()

        assert seen == ["pending"]
        assert h.row()["status"] == "applied"

    def test_without_slow_items_single_write_back(self, scene):
        h = Harness(scene, [fast(key="a"), fast(key="b")])

        h.confirm()

        assert h.message.edit.await_count == 1
        assert "已套用" in h.edits()[0]

    def test_slow_failure_does_not_change_earlier_results(self, scene):
        from starDiscord.setting_changes.errors import SettingError

        h = Harness(
            scene,
            [
                fast(key="f", label="人格微調"),
                slow(
                    key="s",
                    label="Minecraft 伺服器 生存服",
                    error=SettingError("invalid_request", None, "目前連不到 MCSManager"),
                ),
            ],
        )

        h.confirm()

        final = h.edits()[-1]
        assert line_of(final, "人格微調").startswith("✅")
        assert line_of(final, "Minecraft 伺服器 生存服").startswith("❌")
        assert "目前連不到 MCSManager" in final
        assert [i["result"] for i in h.row()["items"]] == ["ok", "目前連不到 MCSManager"]
