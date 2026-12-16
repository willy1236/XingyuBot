"""A-12：`tools/community.py` 的 `propose_community_notify` 與提案項目的套用（經 `ProposalView` 按「確認」）。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上；平台 API 與 YouTube 訂閱一律換成 `FakeApis`。

不能自動測：資訊不足先反問、依 tool 回傳文字向發話者說明（找不到帳號、稍後再試、權限）是模型行為。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import discord
import pytest

from starlib import sqldb
from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.notify_fields import community_spec
from starlib.notify_settings import AccountInfo
from tests.ai_chat.fakes import embed_text
from tests.helpers.dashboard_notifies import GUILD_ID, OK_CHANNEL, OK_ROLE
from tests.helpers.settings import (  # noqa: F401  (fixture)
    confirm_proposal,
    mentions_channel,
    mentions_role,
    settings_guild,
    tool_ctx,
    tx_db,
)
from tests.notifies.test_dashboard_community import FakeApis

TOOL_NAME = "propose_community_notify"
TW = AccountInfo(P.Twitch, "100", "Foo", "foo")
YT = AccountInfo(P.Google, "UCaaaaaaaaaaaaaaaaaaaaaa", "頻道", "@chan")
LIVE = community_spec(N.TwitchLive)
CLIP = community_spec(N.TwitchClip)
YOUTUBE = community_spec(N.Youtube)
NEWS_CHANNEL = 15


@pytest.fixture
def guild():
    return settings_guild()


@pytest.fixture
def ctx(guild):
    return tool_ctx(guild)


@pytest.fixture
def apis(monkeypatch, tx_db):
    monkeypatch.setattr(
        sqldb, "get_websub_config", lambda *a: SimpleNamespace(callback_uri="https://cb", hub_secret="s")
    )
    return FakeApis(monkeypatch)


def tool():
    from starDiscord.ai_chat.tools import community

    found = [t for t in community.TOOLS if t.name == TOOL_NAME]
    assert len(found) == 1, [t.name for t in community.TOOLS]
    return found[0]


async def call(
    ctx, action, specs=(LIVE,), *, platform="twitch", account="foo", channel=None, role=None, message=None
) -> str:
    result = tool().function(
        ctx,
        platform=platform,
        account=account,
        types=[s.key for s in specs],
        action=action,
        channel_id=None if channel is None else str(channel),
        role_id=None if role is None else str(role),
        message=message,
    )
    return await result if inspect.isawaitable(result) else result


def propose(ctx, action, specs=(LIVE,), **kwargs) -> str:
    return asyncio.run(call(ctx, action, specs, **kwargs))


def add(repo, spec, account=TW, channel_id=OK_CHANNEL, role_id=None, message=None):
    repo.insert_notify_communities(
        account.to_community(), [spec.community_type], GUILD_ID, channel_id, role_id, message
    )


def row(repo, spec, account=TW):
    found = repo.get_notify_community_fresh(spec.community_type, account.id, GUILD_ID)
    return None if found is None else (found.channel_id, found.role_id, found.message)


def rendered(items) -> str:
    from starDiscord.ai_chat.proposal import proposal_embed

    return embed_text(proposal_embed(list(items)))


# ── tool 定義與帳號解析 ───────────────────────────────────


# ── 新增 ──────────────────────────────────────────────────


class TestProposeAdd:
    def test_without_manage_channels_is_denied(self, apis, ctx):
        ctx.deps.speaker.guild_permissions = discord.Permissions(manage_guild=True)

        reply = propose(ctx, "add", channel=OK_CHANNEL)

        assert "Manage Channels" in reply
        assert ctx.deps.proposal == []


# ── 修改與刪除 ────────────────────────────────────────────


# ── 確認後套用 ────────────────────────────────────────────


class TestConfirm:
    def test_add(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", (LIVE, CLIP), channel=OK_CHANNEL, role=OK_ROLE)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "✅" in result and "❌" not in result
        assert row(tx_db, LIVE) == row(tx_db, CLIP) == (OK_CHANNEL, OK_ROLE, None)

    def test_update(self, apis, ctx, tx_db, guild):
        add(tx_db, LIVE, message="舊的")
        propose(ctx, "update", message="新的")

        asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert row(tx_db, LIVE) == (OK_CHANNEL, None, "新的")

    def test_delete(self, apis, ctx, tx_db, guild):
        add(tx_db, LIVE)
        propose(ctx, "delete")

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "❌" not in result
        assert row(tx_db, LIVE) is None

    def test_changed_before_confirm(self, apis, ctx, tx_db, guild):
        add(tx_db, LIVE)
        propose(ctx, "update", role=OK_ROLE)
        tx_db.update_notify_community_if(
            N.TwitchLive, TW.id, GUILD_ID, {"channel_id": OK_CHANNEL}, {"channel_id": NEWS_CHANNEL}
        )

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "設定已被變更" in result
        assert mentions_channel(result.split("設定已被變更", 1)[1], NEWS_CHANNEL, "news")
        assert row(tx_db, LIVE) == (NEWS_CHANNEL, None, None)

    def test_bot_cannot_send_before_confirm(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", channel=OK_CHANNEL)
        guild.get_channel(OK_CHANNEL).permissions_for(guild.me).send_messages = False

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "bot 缺少 Send Messages" in result
        assert row(tx_db, LIVE) is None
