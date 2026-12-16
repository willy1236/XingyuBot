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
    make_owner,
    next_id,
)

MC_PERMISSION_NAME = "Manage Channels 或 bot 擁有者"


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
def scene():
    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, "改設定", mentions=[bot.user])
    yield SimpleNamespace(bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger)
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
            view = ProposalView(
                bot=self.scene.bot, user_id=self.scene.speaker.id, guild=self.scene.guild, items=list(self.items)
            )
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


# ── 權限 ─────────────────────────────────────────────────


class TestMcserverOperatorPermission:
    def test_other_permissions_still_guild_level(self, scene):
        from starDiscord.ai_chat.proposal import has_permission

        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)
        make_owner(scene.bot, scene.speaker)

        assert run(has_permission(scene.bot, scene.speaker, "manage_guild")) is False
        assert run(has_permission(scene.bot, scene.speaker, "manage_channels")) is True
        assert run(has_permission(scene.bot, None, "mcserver_operator")) is False

    def test_confirm_rechecks_mcserver_operator(self, scene):
        item = slow()
        h = Harness(scene, [item])
        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)

        h.confirm()

        assert item.log == []
        assert "權限不足" in block_of(h.edits()[-1], item.label)


# ── after_key ────────────────────────────────────────────


class TestAfterKey:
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
