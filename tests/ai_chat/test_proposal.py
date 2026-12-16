"""A-07：提案框架（`starDiscord.ai_chat.proposal`）——`propose`、提案 embed、`ProposalView` 的確認／取消／失效與逐項套用。

變更項目用測試自己的 `ChangeItem` 子類別（`fake_change`），套用結果由測試指定；`ai_proposal` 走真的測試資料庫
（View 在 bot loop 上經 thread 寫入全域 `sqldb`），測試先插入一筆 `pending` 列，結束時以伺服器 ID 刪除。

時間接縫：提案在貼出時起算 5 分鐘失效，點擊不延長；測試以 monkeypatch `proposal.monotonic` 控制時間。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from functools import cache
from types import SimpleNamespace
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
    next_id,
)

ONLY_PROPOSER = "只有提出的人能確認"
ADDED = "已加入提案，等待發話者確認"
DENIED_MANAGE_GUILD = "發話者沒有 Manage Server 權限，不能提出這項變更"


@cache
def fake_change_cls():
    from starDiscord.ai_chat.proposal import ChangeItem

    @dataclass(frozen=True)
    class FakeChange(ChangeItem):
        key: str = "fake"
        label: str = "測試設定"
        before: str | None = "舊值"
        after: str | None = "新值"
        notes: tuple[str, ...] = ()
        permission: str = "manage_guild"
        error: BaseException | None = field(default=None, compare=False)
        result_note: str | None = None
        applied: list = field(default_factory=list, compare=False)

        async def apply(self, guild):
            self.applied.append(guild)
            if self.error is not None:
                raise self.error
            return self.result_note

        def render_current(self, current):
            return "（無）" if current is None else str(current.get("value"))

    return FakeChange


def fake_change(**kwargs):
    return fake_change_cls()(**kwargs)


def run(coro):
    return asyncio.run(coro)


# ── 場景 ──────────────────────────────────────────────────


@pytest.fixture
def scene():
    """伺服器、頻道、有伺服器層級 Manage Server／Manage Channels 的發話者、另一位成員。"""
    bot = make_bot()
    guild = make_guild(bot)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    other = make_member(guild, name="路人")
    other.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    members = {speaker.id: speaker, other.id: other}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, f"{bot.user.mention} 改一下設定", mentions=[bot.user])
    yield SimpleNamespace(bot=bot, guild=guild, channel=channel, speaker=speaker, other=other, trigger=trigger)
    delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_proposal", "guild_id = :g", {"g": guild.id})


def make_ctx(scene):
    from starDiscord.ai_chat.agent import ChatDeps

    deps = ChatDeps(
        bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
    )
    return SimpleNamespace(deps=deps)


def items_json(items) -> str:
    return json.dumps(
        [{"key": i.key, "label": i.label, "before": i.before, "after": i.after, "result": None} for i in items],
        ensure_ascii=False,
    )


def proposal_message(scene) -> MagicMock:
    """貼出提案的那則 bot 訊息；`edit` 記錄之後寫回的結果。"""
    msg = MagicMock(spec=discord.Message)
    msg.id = next_id()
    msg.channel = scene.channel
    msg.guild = scene.guild
    msg.edit = AsyncMock()
    return msg


def insert_pending(scene, message, items) -> None:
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
                "m": message.id,
                "items": items_json(items),
            },
        )


def proposal_rows(message) -> list:
    with real_sqldb.engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT * FROM ai_chat.ai_proposal WHERE message_id = :m ORDER BY id"), {"m": message.id}
            ).mappings()
        )


class Harness:
    """建立 View、按按鈕（照 py-cord 的派發順序：interaction_check → 失敗時 on_check_failure，否則 callback）。"""

    def __init__(self, scene, items):
        self.scene = scene
        self.items = items
        self.message = proposal_message(scene)
        insert_pending(scene, self.message, items)
        self.view = None

    async def build(self):
        from starDiscord.ai_chat.proposal import ProposalView

        self.view = ProposalView(
            bot=self.scene.bot, user_id=self.scene.speaker.id, guild=self.scene.guild, items=list(self.items)
        )
        self.view.message = self.message
        return self.view

    def button(self, label: str):
        matches = [c for c in self.view.children if isinstance(c, discord.ui.Button) and c.label == label]
        assert len(matches) == 1, [getattr(c, "label", None) for c in self.view.children]
        return matches[0]

    async def press(self, label: str, user) -> MagicMock:
        if self.view is None:
            await self.build()
        it = make_interaction(user, self.message)
        item = self.button(label)
        if await self.view.interaction_check(it):
            await item.callback(it)
        else:
            await self.view.on_check_failure(it)
        return it

    def final_text(self) -> str:
        """最後一次 `message.edit` 寫回的內容（套用結果）。"""
        assert self.message.edit.await_count >= 1, "結果要用 message.edit 寫回"
        return call_rendered_text(self.message.edit.await_args)

    def all_texts(self, it=None) -> str:
        calls = list(self.message.edit.await_args_list)
        if it is not None:
            calls += list(it.response.edit_message.await_args_list)
        return "\n".join(call_rendered_text(c) for c in calls)

    def buttons_disabled(self) -> bool:
        buttons = [c for c in self.view.children if isinstance(c, discord.ui.Button)]
        return bool(buttons) and all(b.disabled for b in buttons)


# ── propose ───────────────────────────────────────────────


class TestPropose:
    def test_without_guild_manage_server_is_denied_and_not_added(self, scene):
        from starDiscord.ai_chat.proposal import propose

        scene.speaker.guild_permissions = discord.Permissions.none()
        ctx = make_ctx(scene)

        assert run(propose(ctx, fake_change(permission="manage_guild"))) == DENIED_MANAGE_GUILD
        assert ctx.deps.proposal == []

    def test_channel_level_permission_is_not_enough(self, scene):
        """在某頻道有權限、伺服器層級沒有時同樣不能提出。"""
        from starDiscord.ai_chat.proposal import propose

        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.channel.permissions_for = MagicMock(return_value=discord.Permissions.all())
        ctx = make_ctx(scene)

        assert run(propose(ctx, fake_change())) == DENIED_MANAGE_GUILD
        assert ctx.deps.proposal == []


# ── 提案 embed ────────────────────────────────────────────


# ── ProposalView ──────────────────────────────────────────


class TestOnlyProposer:
    @pytest.mark.parametrize("label", ["確認"])
    def test_other_member_gets_ephemeral_and_proposal_unchanged(self, scene, label):
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.build()
            return await h.press(label, scene.other)

        it = run(go())

        it.response.send_message.assert_awaited_once()
        call = it.response.send_message.await_args
        assert ONLY_PROPOSER in call_rendered_text(call)
        assert call.kwargs.get("ephemeral") is True
        assert item.applied == []
        h.message.edit.assert_not_awaited()
        it.response.edit_message.assert_not_awaited()
        assert not any(getattr(b, "disabled", False) for b in h.view.children)
        assert [r["status"] for r in proposal_rows(h.message)] == ["pending"]


class TestCancel:
    def test_cancel_marks_cancelled_and_changes_nothing(self, scene):
        item = fake_change()
        h = Harness(scene, [item])

        it = run(h.press("取消", scene.speaker))

        assert item.applied == []
        assert "已取消" in h.all_texts(it)
        assert h.buttons_disabled()
        [row] = proposal_rows(h.message)
        assert row["status"] == "cancelled"
        assert row["decided_at"] is not None


class TestExpiry:
    def _with_clock(self, monkeypatch):
        from starDiscord.ai_chat import proposal

        clock = [1000.0]
        monkeypatch.setattr(proposal, "monotonic", lambda: clock[0])
        return clock

    def test_confirm_after_5_minutes_from_posting_is_expired(self, scene, monkeypatch):
        clock = self._with_clock(monkeypatch)
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.build()
            clock[0] += 301
            return await h.press("確認", scene.speaker)

        it = run(go())

        assert item.applied == []
        assert "已失效" in h.all_texts(it)
        assert h.buttons_disabled()
        assert [r["status"] for r in proposal_rows(h.message)] == ["expired"]


class TestConfirm:
    def test_permission_rechecked_per_item(self, scene):
        guild_item = fake_change(key="g", label="伺服器設定", permission="manage_guild")
        channel_item = fake_change(key="c", label="頻道設定", permission="manage_channels")
        h = Harness(scene, [guild_item, channel_item])
        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)

        run(h.press("確認", scene.speaker))

        assert guild_item.applied == []
        assert channel_item.applied == [scene.guild]
        [row] = proposal_rows(h.message)
        assert [i["result"] for i in row["items"]] == ["權限不足", "ok"]

    def test_conflict_shows_changed_and_current_value(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        h = Harness(scene, [fake_change(error=SettingConflict({"value": "別人改的值"}))])

        run(h.press("確認", scene.speaker))

        assert "❌" in h.final_text()
        assert "設定已被變更，目前：別人改的值" in h.final_text()
        [row] = proposal_rows(h.message)
        assert row["items"][0]["result"] == "設定已被變更，目前：別人改的值"

    def test_unexpected_exception_is_apply_failed_and_logged(self, scene, caplog):
        boom = RuntimeError("db down")
        h = Harness(scene, [fake_change(error=boom)])

        with caplog.at_level(logging.WARNING):
            run(h.press("確認", scene.speaker))

        assert "❌" in h.final_text() and "套用失敗" in h.final_text()
        assert "db down" not in h.final_text()
        assert any(r.exc_info and r.exc_info[1] is boom for r in caplog.records), (
            "未預期例外要帶 exc_info 記錄（送 Sentry）"
        )
        [row] = proposal_rows(h.message)
        assert row["items"][0]["result"] == "套用失敗"

    def test_second_confirm_does_not_apply_again(self, scene):
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.press("確認", scene.speaker)
            if not h.button("確認").disabled:
                await h.press("確認", scene.speaker)

        run(go())

        assert item.applied == [scene.guild]
