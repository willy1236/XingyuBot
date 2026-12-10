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
    embed_text,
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
REPLACED = "已更新提案中的這一項"
DENIED_MANAGE_GUILD = "發話者沒有 Manage Server 權限，不能提出這項變更"
DENIED_MANAGE_CHANNELS = "發話者沒有 Manage Channels 權限，不能提出這項變更"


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
    def test_with_permission_adds_to_deps_proposal(self, scene):
        from starDiscord.ai_chat.proposal import propose

        ctx = make_ctx(scene)
        item = fake_change()

        assert run(propose(ctx, item)) == ADDED
        assert ctx.deps.proposal == [item]

    def test_deps_proposal_defaults_to_empty(self, scene):
        assert make_ctx(scene).deps.proposal == []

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

    def test_manage_channels_item_checks_manage_channels(self, scene):
        from starDiscord.ai_chat.proposal import propose

        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)
        ctx = make_ctx(scene)

        assert run(propose(ctx, fake_change(permission="manage_channels"))) == DENIED_MANAGE_CHANNELS
        assert ctx.deps.proposal == []

    def test_same_key_replaces_existing_item(self, scene):
        from starDiscord.ai_chat.proposal import propose

        ctx = make_ctx(scene)
        first, other, second = fake_change(key="a", after="一"), fake_change(key="b"), fake_change(key="a", after="二")

        run(propose(ctx, first))
        run(propose(ctx, other))

        assert run(propose(ctx, second)) == REPLACED
        assert len(ctx.deps.proposal) == 2
        assert second in ctx.deps.proposal and other in ctx.deps.proposal
        assert first not in ctx.deps.proposal


# ── 提案 embed ────────────────────────────────────────────


class TestProposalEmbed:
    def test_each_item_one_line_before_arrow_after(self):
        from starDiscord.ai_chat.proposal import proposal_embed

        rendered = embed_text(proposal_embed([fake_change(label="AI 人格微調", before="舊說明", after="新說明")]))

        assert "AI 人格微調：舊說明 → 新說明" in rendered

    def test_new_item_shows_none_marker_as_before(self):
        from starDiscord.ai_chat.proposal import proposal_embed

        rendered = embed_text(proposal_embed([fake_change(before=None, after="新說明")]))

        assert "（無） → 新說明" in rendered

    def test_deleted_item_is_marked(self):
        from starDiscord.ai_chat.proposal import proposal_embed

        rendered = embed_text(
            proposal_embed(
                [fake_change(key="keep", label="保留項"), fake_change(key="del", label="刪除項", after=None)]
            )
        )

        delete_lines = [line for line in rendered.splitlines() if "刪除項" in line]
        assert delete_lines and all(line.lstrip().startswith("🗑 刪除") for line in delete_lines), rendered
        assert not any(line.lstrip().startswith("🗑") for line in rendered.splitlines() if "保留項" in line)

    def test_notes_are_listed(self):
        from starDiscord.ai_chat.proposal import proposal_embed

        rendered = embed_text(proposal_embed([fake_change(notes=("bot 在該頻道不能發言",))]))

        assert "bot 在該頻道不能發言" in rendered


# ── ProposalView ──────────────────────────────────────────


class TestOnlyProposer:
    @pytest.mark.parametrize("label", ["確認", "取消"])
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
    def test_on_timeout_marks_expired_and_disables_buttons(self, scene):
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.build()
            await h.view.on_timeout()

        run(go())

        assert "已失效" in h.final_text()
        assert h.buttons_disabled()
        assert item.applied == []
        [row] = proposal_rows(h.message)
        assert row["status"] == "expired"
        assert row["decided_at"] is not None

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

    def test_clicks_do_not_extend_the_deadline(self, scene, monkeypatch):
        """他人在 4 分鐘時按了按鈕（py-cord 會重設 View 的 timeout），發話者在 5 分 1 秒按確認仍已失效。"""
        clock = self._with_clock(monkeypatch)
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.build()
            clock[0] += 240
            await h.press("確認", scene.other)
            clock[0] += 61
            return await h.press("確認", scene.speaker)

        it = run(go())

        assert item.applied == []
        assert "已失效" in h.all_texts(it)
        assert [r["status"] for r in proposal_rows(h.message)] == ["expired"]

    def test_confirm_just_before_deadline_still_applies(self, scene, monkeypatch):
        clock = self._with_clock(monkeypatch)
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.build()
            clock[0] += 299
            await h.press("確認", scene.speaker)

        run(go())

        assert item.applied == [scene.guild]
        assert [r["status"] for r in proposal_rows(h.message)] == ["applied"]


class TestConfirm:
    def test_confirm_responds_with_applying_then_writes_result(self, scene):
        item = fake_change()
        h = Harness(scene, [item])

        it = run(h.press("確認", scene.speaker))

        it.response.edit_message.assert_awaited_once()
        assert "套用中" in call_rendered_text(it.response.edit_message.await_args)
        assert item.applied == [scene.guild]
        assert "✅" in h.final_text()
        assert "❌" not in h.final_text()
        assert h.buttons_disabled()
        [row] = proposal_rows(h.message)
        assert row["status"] == "applied"
        assert row["decided_at"] is not None
        assert [i["result"] for i in row["items"]] == ["ok"]

    def test_success_note_is_shown(self, scene):
        h = Harness(scene, [fake_change(result_note="已同步到 YouTube")])

        run(h.press("確認", scene.speaker))

        assert "已同步到 YouTube" in h.final_text()

    def test_member_left_guild_is_permission_denied(self, scene):
        item = fake_change()
        h = Harness(scene, [item])
        scene.guild.get_member = lambda uid: None

        run(h.press("確認", scene.speaker))

        assert item.applied == []
        assert "❌" in h.final_text() and "權限不足" in h.final_text()
        [row] = proposal_rows(h.message)
        assert row["status"] == "applied"
        assert row["items"][0]["result"] == "權限不足"

    def test_lost_manage_server_before_confirm_is_permission_denied(self, scene):
        item = fake_change()
        h = Harness(scene, [item])
        scene.speaker.guild_permissions = discord.Permissions.none()

        run(h.press("確認", scene.speaker))

        assert item.applied == []
        assert "權限不足" in h.final_text()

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

    def test_conflict_with_deleted_setting_renders_current_none(self, scene):
        from starDiscord.setting_changes.errors import SettingConflict

        h = Harness(scene, [fake_change(error=SettingConflict(None))])

        run(h.press("確認", scene.speaker))

        assert "設定已被變更，目前：（無）" in h.final_text()

    def test_setting_exists_is_reported_as_changed(self, scene):
        from starDiscord.setting_changes.errors import SettingExists

        h = Harness(scene, [fake_change(before=None, error=SettingExists({"value": "已有的值"}))])

        run(h.press("確認", scene.speaker))

        assert "設定已被變更，目前：已有的值" in h.final_text()

    def test_other_setting_error_shows_reason(self, scene):
        from starDiscord.setting_changes.errors import SettingError

        h = Harness(scene, [fake_change(error=SettingError("invalid_field", "channel_id", "bot 無法在該頻道發言"))])

        run(h.press("確認", scene.speaker))

        assert "❌" in h.final_text() and "bot 無法在該頻道發言" in h.final_text()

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

    def test_multiple_items_apply_independently(self, scene):
        from starDiscord.setting_changes.errors import SettingError

        ok = fake_change(key="a", label="第一項")
        bad = fake_change(key="b", label="第二項", error=SettingError("invalid_field", "role_id", "身分組不存在"))
        removed = fake_change(key="c", label="第三項", after=None)
        h = Harness(scene, [ok, bad, removed])

        run(h.press("確認", scene.speaker))

        assert ok.applied == [scene.guild] and bad.applied == [scene.guild] and removed.applied == [scene.guild]
        final = h.final_text()
        assert final.count("✅") == 2, final
        assert final.count("❌") == 1, final
        assert "身分組不存在" in final
        assert "🗑" in final
        [row] = proposal_rows(h.message)
        assert [i["result"] for i in row["items"]] == ["ok", "身分組不存在", "ok"]
        assert [i["label"] for i in row["items"]] == ["第一項", "第二項", "第三項"]
        assert row["items"][2]["after"] is None

    def test_second_confirm_does_not_apply_again(self, scene):
        item = fake_change()
        h = Harness(scene, [item])

        async def go():
            await h.press("確認", scene.speaker)
            if not h.button("確認").disabled:
                await h.press("確認", scene.speaker)

        run(go())

        assert item.applied == [scene.guild]
