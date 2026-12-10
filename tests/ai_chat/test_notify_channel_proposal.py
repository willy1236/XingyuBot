"""A-11：`tools/notify_channels.py` 的 `propose_channel_notify` 與提案項目的套用（經 `ProposalView` 按「確認」）。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上。

不能自動測：「沒有 Manage Channels 時 bot 說明需要的權限」與「資訊不足先反問」是模型行為，這裡只驗證 tool 回給模型的文字
與提案沒有加入。
"""

from __future__ import annotations

import asyncio
import inspect

import discord
import pytest

from starlib.database import NotifyChannelType as T
from starlib.notify_fields import CHANNEL_SPECS, MESSAGE_MAX_LENGTH, channel_spec
from tests.ai_chat.fakes import embed_text
from tests.helpers.dashboard_notifies import (
    GUILD_ID,
    LOCKED_ROLE,
    NO_SEND_CHANNEL,
    OK_CHANNEL,
    OK_ROLE,
)
from tests.helpers.settings import (  # noqa: F401  (fixture)
    confirm_proposal,
    mentions_channel,
    mentions_role,
    settings_guild,
    tool_ctx,
    tx_db,
)

TOOL_NAME = "propose_channel_notify"
ANNOUNCE = channel_spec(T.AllAnnouncements)
QUAKE = channel_spec(T.MajorQuakeNotifications)
MEMBER_JOIN = channel_spec(T.MemberJoin)
NEWS_CHANNEL = 15


@pytest.fixture
def guild():
    return settings_guild()


@pytest.fixture
def ctx(guild):
    return tool_ctx(guild)


def tool():
    from starDiscord.ai_chat.tools import notify_channels

    found = [t for t in notify_channels.TOOLS if t.name == TOOL_NAME]
    assert len(found) == 1, [t.name for t in notify_channels.TOOLS]
    return found[0]


async def call(ctx, spec, *, channel=None, role=None, message=None, delete=False) -> str:
    result = tool().function(
        ctx,
        notify_type=spec.key,
        channel_id=None if channel is None else str(channel),
        role_id=None if role is None else str(role),
        message=message,
        delete=delete,
    )
    return await result if inspect.isawaitable(result) else result


def propose(ctx, spec, **kwargs) -> str:
    return asyncio.run(call(ctx, spec, **kwargs))


def row(repo, spec):
    found = repo.get_notify_channel_fresh(GUILD_ID, spec.channel_type)
    return None if found is None else (found.channel_id, found.role_id, found.message)


def only_item(ctx):
    [item] = ctx.deps.proposal
    return item


def rendered(item) -> str:
    from starDiscord.ai_chat.proposal import proposal_embed

    return embed_text(proposal_embed([item]))


# ── tool 定義 ─────────────────────────────────────────────


class TestToolDefinition:
    def test_registered_in_reply_agent(self):
        from starDiscord.ai_chat.agent import _collect_tools

        assert TOOL_NAME in [t.name for t in _collect_tools()]

    def test_schema(self):
        props = tool().tool_def.parameters_json_schema["properties"]
        assert set(props) == {"notify_type", "channel_id", "role_id", "message", "delete"}
        assert set(props["notify_type"]["enum"]) == {s.key for s in CHANNEL_SPECS}
        for name in ("channel_id", "role_id", "message"):
            types = {t.get("type") for t in props[name].get("anyOf", [props[name]])}
            assert types <= {"string", "null"}, (name, props[name])

    def test_description_lists_names_and_keys(self):
        definition = tool().tool_def
        text = f"{definition.description}\n{definition.parameters_json_schema}"
        for spec in CHANNEL_SPECS:
            assert spec.name in text and spec.key in text, spec


# ── 提案 ──────────────────────────────────────────────────


class TestProposeAdd:
    def test_adds_item_without_writing(self, tx_db, ctx):
        reply = propose(ctx, ANNOUNCE, channel=OK_CHANNEL, role=OK_ROLE)

        assert reply == "已加入提案，等待發話者確認"
        item = only_item(ctx)
        assert (item.key, item.label, item.permission) == (
            ANNOUNCE.key,
            f"頻道通知：{ANNOUNCE.name}",
            "manage_channels",
        )
        assert item.before is None
        assert mentions_channel(item.after, OK_CHANNEL, "general") and mentions_role(item.after, OK_ROLE, "ping")
        assert f"頻道通知：{ANNOUNCE.name}：（無） → " in rendered(item)
        assert row(tx_db, ANNOUNCE) is None

    def test_after_shows_custom_message(self, tx_db, ctx):
        propose(ctx, MEMBER_JOIN, channel=OK_CHANNEL, message="歡迎加入")

        assert "歡迎加入" in only_item(ctx).after

    def test_without_channel_is_not_added(self, tx_db, ctx):
        reply = propose(ctx, ANNOUNCE, role=OK_ROLE)

        assert reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize(
        ("spec", "kwargs", "reason"),
        [
            (ANNOUNCE, {"channel": 999}, "頻道不存在"),
            (ANNOUNCE, {"channel": NO_SEND_CHANNEL}, "bot 缺少 Send Messages"),
            (ANNOUNCE, {"channel": OK_CHANNEL, "role": LOCKED_ROLE}, "bot 無法 tag（未開啟「允許任何人提及」）"),
            (
                MEMBER_JOIN,
                {"channel": OK_CHANNEL, "message": "x" * (MESSAGE_MAX_LENGTH + 1)},
                "自訂文字不能超過 2000 字",
            ),
        ],
        ids=["missing", "no_send", "locked_role", "long_message"],
    )
    def test_invalid_fields_return_reason(self, tx_db, ctx, spec, kwargs, reason):
        reply = propose(ctx, spec, **kwargs)

        assert reason in reply
        assert ctx.deps.proposal == []

    def test_non_numeric_id_returns_message(self, tx_db, ctx):
        reply = propose(ctx, ANNOUNCE, channel="公告")

        assert reply
        assert ctx.deps.proposal == []

    def test_without_manage_channels_is_denied(self, tx_db, ctx):
        ctx.deps.speaker.guild_permissions = discord.Permissions(manage_guild=True)

        reply = propose(ctx, ANNOUNCE, channel=OK_CHANNEL)

        assert "Manage Channels" in reply
        assert ctx.deps.proposal == []


class TestProposeUpdate:
    def test_shows_old_and_new_and_keeps_unspecified_fields(self, tx_db, ctx):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)

        propose(ctx, ANNOUNCE, channel=NEWS_CHANNEL)

        item = only_item(ctx)
        assert mentions_channel(item.before, OK_CHANNEL, "general")
        assert mentions_channel(item.after, NEWS_CHANNEL, "news") and mentions_role(item.after, OK_ROLE, "ping")

    def test_empty_string_clears_role(self, tx_db, ctx, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)

        propose(ctx, ANNOUNCE, role="")
        asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert row(tx_db, ANNOUNCE) == (OK_CHANNEL, None, None)

    def test_same_value_is_not_added(self, tx_db, ctx):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)

        reply = propose(ctx, ANNOUNCE, channel=OK_CHANNEL)

        assert reply
        assert ctx.deps.proposal == []


class TestProposeDelete:
    def test_marked_as_delete(self, tx_db, ctx):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)

        propose(ctx, ANNOUNCE, delete=True)

        item = only_item(ctx)
        assert item.after is None
        assert mentions_channel(item.before, OK_CHANNEL, "general")
        assert f"🗑 刪除 頻道通知：{ANNOUNCE.name}" in rendered(item)
        assert row(tx_db, ANNOUNCE) == (OK_CHANNEL, OK_ROLE, None)

    def test_missing_setting_is_not_added(self, tx_db, ctx):
        reply = propose(ctx, ANNOUNCE, delete=True)

        assert reply
        assert ctx.deps.proposal == []


# ── 確認後套用 ────────────────────────────────────────────


class TestConfirm:
    def test_add(self, tx_db, ctx, guild):
        propose(ctx, ANNOUNCE, channel=OK_CHANNEL, role=OK_ROLE)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "✅" in result and "❌" not in result
        assert row(tx_db, ANNOUNCE) == (OK_CHANNEL, OK_ROLE, None)

    def test_update(self, tx_db, ctx, guild):
        tx_db.add_notify_channel(GUILD_ID, T.MemberJoin, OK_CHANNEL, None, "舊的")
        propose(ctx, MEMBER_JOIN, message="新的")

        asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert row(tx_db, MEMBER_JOIN) == (OK_CHANNEL, None, "新的")

    def test_delete(self, tx_db, ctx, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL, OK_ROLE)
        propose(ctx, ANNOUNCE, delete=True)

        asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert row(tx_db, ANNOUNCE) is None

    def test_channel_deleted_before_confirm_only_fails_that_item(self, tx_db, ctx, guild):
        propose(ctx, ANNOUNCE, channel=OK_CHANNEL)
        propose(ctx, QUAKE, channel=NEWS_CHANNEL)
        guild.deleted.add(OK_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "❌" in result and "頻道不存在" in result and "✅" in result
        assert row(tx_db, ANNOUNCE) is None
        assert row(tx_db, QUAKE) == (NEWS_CHANNEL, None, None)

    def test_role_unmentionable_before_confirm(self, tx_db, ctx, guild):
        propose(ctx, ANNOUNCE, channel=OK_CHANNEL, role=OK_ROLE)
        guild.get_role(OK_ROLE).mentionable = False

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "bot 無法 tag（未開啟「允許任何人提及」）" in result
        assert row(tx_db, ANNOUNCE) is None

    def test_changed_by_dashboard_before_confirm(self, tx_db, ctx, guild):
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, OK_CHANNEL)
        propose(ctx, ANNOUNCE, role=OK_ROLE)
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "設定已被變更" in result
        assert mentions_channel(result.split("設定已被變更", 1)[1], NEWS_CHANNEL, "news")
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, None, None)

    def test_added_by_dashboard_before_confirm(self, tx_db, ctx, guild):
        propose(ctx, ANNOUNCE, channel=OK_CHANNEL)
        tx_db.add_notify_channel(GUILD_ID, T.AllAnnouncements, NEWS_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "設定已被變更" in result
        assert mentions_channel(result.split("設定已被變更", 1)[1], NEWS_CHANNEL, "news")
        assert row(tx_db, ANNOUNCE) == (NEWS_CHANNEL, None, None)
