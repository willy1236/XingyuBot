"""A-12：`tools/community.py` 的 `propose_community_notify` 與提案項目的套用（經 `ProposalView` 按「確認」）。

寫入走全域 `sqldb`，由 `tx_db` 綁在外層交易上；平台 API 與 YouTube 訂閱一律換成 `FakeApis`。

不能自動測：資訊不足先反問、依 tool 回傳文字向發話者說明（找不到帳號、稍後再試、權限）是模型行為。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from types import SimpleNamespace

import discord
import pytest

from starlib import notify_settings, sqldb
from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.notify_fields import COMMUNITY_SPECS, community_spec
from starlib.notify_settings import AccountInfo
from tests.ai_chat.fakes import embed_text
from tests.helpers.dashboard_notifies import GUILD_ID, LOCKED_ROLE, NO_SEND_CHANNEL, OK_CHANNEL, OK_ROLE
from tests.helpers.settings import (  # noqa: F401  (fixture)
    confirm_proposal,
    mentions_channel,
    mentions_role,
    settings_guild,
    tool_ctx,
    tx_db,
)
from tests.notifies.test_dashboard_community import FakeApis, http_error

TOOL_NAME = "propose_community_notify"
TW = AccountInfo(P.Twitch, "100", "Foo", "foo")
YT = AccountInfo(P.Google, "UCaaaaaaaaaaaaaaaaaaaaaa", "頻道", "@chan")
LIVE = community_spec(N.TwitchLive)
CLIP = community_spec(N.TwitchClip)
YOUTUBE = community_spec(N.Youtube)
NEWS_CHANNEL = 15
PUSH_FAILED_NOTE = "YouTube 即時推播訂閱失敗"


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


class TestToolDefinition:
    def test_registered_in_reply_agent(self):
        from starDiscord.ai_chat.agent import _collect_tools

        assert TOOL_NAME in [t.name for t in _collect_tools()]

    def test_schema(self):
        schema = tool().tool_def.parameters_json_schema
        props = schema["properties"]
        assert set(props) == {"platform", "account", "types", "action", "channel_id", "role_id", "message"}
        assert set(props["platform"]["enum"]) == {"twitch", "youtube", "twitter"}
        assert set(props["action"]["enum"]) == {"add", "update", "delete"}
        assert set(props["types"]["items"]["enum"]) == {s.key for s in COMMUNITY_SPECS}
        for name in ("channel_id", "role_id"):
            types = {t.get("type") for t in props[name].get("anyOf", [props[name]])}
            assert types <= {"string", "null"}, (name, props[name])


class TestResolve:
    def test_runs_in_a_thread(self, apis, ctx, monkeypatch):
        threads: list[int] = []

        def get_user(login):
            threads.append(threading.get_ident())
            return apis.tw_user

        monkeypatch.setattr(notify_settings, "tw_api", SimpleNamespace(get_user=get_user, get_user_by_id=get_user))

        propose(ctx, "add", account="https://twitch.tv/Foo", channel=OK_CHANNEL)

        assert threads and threading.get_ident() not in threads
        assert len(ctx.deps.proposal) == 1

    @pytest.mark.parametrize("account", ["foo", "bad name"], ids=["not_found", "unsupported_format"])
    def test_unknown_account(self, apis, ctx, account):
        apis.tw_user = None

        reply = propose(ctx, "add", account=account, channel=OK_CHANNEL)

        assert "找不到該帳號" in reply
        assert ctx.deps.proposal == []

    def test_platform_unavailable(self, apis, ctx):
        apis.tw_error = http_error(500)

        reply = propose(ctx, "add", channel=OK_CHANNEL)

        assert "目前無法向平台查詢" in reply
        assert ctx.deps.proposal == []


# ── 新增 ──────────────────────────────────────────────────


class TestProposeAdd:
    def test_multiple_types_are_one_item(self, apis, ctx, tx_db):
        reply = propose(ctx, "add", (LIVE, CLIP), channel=OK_CHANNEL, role=OK_ROLE)

        assert reply == "已加入提案，等待發話者確認"
        [item] = ctx.deps.proposal
        assert (item.key, item.permission) == (f"community:add:{TW.id}", "manage_channels")
        assert item.before is None
        assert mentions_channel(item.after, OK_CHANNEL, "general") and mentions_role(item.after, OK_ROLE, "ping")
        text = rendered([item])
        assert "Foo（foo）" in text
        assert LIVE.name in text and CLIP.name in text
        assert row(tx_db, LIVE) is None and row(tx_db, CLIP) is None

    def test_existing_type_is_reported_and_nothing_added(self, apis, ctx, tx_db):
        add(tx_db, LIVE)

        reply = propose(ctx, "add", (LIVE, CLIP), channel=NEWS_CHANNEL)

        assert LIVE.name in reply and CLIP.name not in reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize(
        ("specs", "kwargs"),
        [((), {"channel": OK_CHANNEL}), ((YOUTUBE,), {"channel": OK_CHANNEL}), ((LIVE,), {})],
        ids=["no_types", "other_platform", "no_channel"],
    )
    def test_incomplete_request_is_not_added(self, apis, ctx, specs, kwargs):
        reply = propose(ctx, "add", specs, **kwargs)

        assert reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"channel": 999}, "頻道不存在"),
            ({"channel": NO_SEND_CHANNEL}, "bot 缺少 Send Messages"),
            ({"channel": OK_CHANNEL, "role": LOCKED_ROLE}, "bot 無法 tag（未開啟「允許任何人提及」）"),
            ({"channel": OK_CHANNEL, "message": "x" * 2001}, "自訂文字不能超過 2000 字"),
        ],
        ids=["missing", "no_send", "locked_role", "long_message"],
    )
    def test_invalid_fields_return_reason(self, apis, ctx, kwargs, reason):
        reply = propose(ctx, "add", **kwargs)

        assert reason in reply
        assert ctx.deps.proposal == []

    def test_without_manage_channels_is_denied(self, apis, ctx):
        ctx.deps.speaker.guild_permissions = discord.Permissions(manage_guild=True)

        reply = propose(ctx, "add", channel=OK_CHANNEL)

        assert "Manage Channels" in reply
        assert ctx.deps.proposal == []


# ── 修改與刪除 ────────────────────────────────────────────


class TestProposeUpdateDelete:
    def test_update_is_one_item_per_type_and_keeps_unspecified_fields(self, apis, ctx, tx_db):
        add(tx_db, LIVE, role_id=OK_ROLE, message="舊的")
        add(tx_db, CLIP)

        propose(ctx, "update", (LIVE, CLIP), channel=NEWS_CHANNEL)

        items = {i.key: i for i in ctx.deps.proposal}
        assert set(items) == {f"{LIVE.key}:{TW.id}", f"{CLIP.key}:{TW.id}"}
        live = items[f"{LIVE.key}:{TW.id}"]
        assert mentions_channel(live.before, OK_CHANNEL, "general")
        assert mentions_channel(live.after, NEWS_CHANNEL, "news")
        assert mentions_role(live.after, OK_ROLE, "ping") and "舊的" in live.after
        text = rendered([live])
        assert "Foo（foo）" in text and LIVE.name in text

    def test_delete_is_marked(self, apis, ctx, tx_db):
        add(tx_db, LIVE)

        propose(ctx, "delete")

        [item] = ctx.deps.proposal
        assert item.after is None
        text = rendered([item])
        assert "🗑 刪除" in text and "Foo（foo）" in text and LIVE.name in text
        assert row(tx_db, LIVE) is not None

    @pytest.mark.parametrize("action", ["update", "delete"])
    def test_missing_setting_is_not_added(self, apis, ctx, tx_db, action):
        reply = propose(ctx, action, channel=OK_CHANNEL if action == "update" else None)

        assert reply
        assert ctx.deps.proposal == []


# ── 確認後套用 ────────────────────────────────────────────


class TestConfirm:
    def test_add(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", (LIVE, CLIP), channel=OK_CHANNEL, role=OK_ROLE)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "✅" in result and "❌" not in result
        assert row(tx_db, LIVE) == row(tx_db, CLIP) == (OK_CHANNEL, OK_ROLE, None)

    def test_type_added_by_someone_else_blocks_whole_item(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", (LIVE, CLIP), channel=OK_CHANNEL)
        add(tx_db, LIVE, channel_id=NEWS_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "❌" in result and "設定已被變更" in result
        assert f"已存在：{LIVE.name}" in result
        assert row(tx_db, CLIP) is None
        assert row(tx_db, LIVE) == (NEWS_CHANNEL, None, None)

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

    def test_deleted_channel_only_fails_that_item(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", (LIVE,), channel=OK_CHANNEL)
        propose(ctx, "add", (YOUTUBE,), platform="youtube", account="@chan", channel=NEWS_CHANNEL)
        guild.deleted.add(OK_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "❌" in result and "頻道不存在" in result and "✅" in result
        assert row(tx_db, LIVE) is None
        assert row(tx_db, YOUTUBE, YT) == (NEWS_CHANNEL, None, None)

    def test_bot_cannot_send_before_confirm(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", channel=OK_CHANNEL)
        guild.get_channel(OK_CHANNEL).permissions_for(guild.me).send_messages = False

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "bot 缺少 Send Messages" in result
        assert row(tx_db, LIVE) is None

    @pytest.mark.parametrize("action", ["add", "update"])
    def test_youtube_push_failure_is_noted(self, apis, ctx, tx_db, guild, action):
        if action == "update":
            add(tx_db, YOUTUBE, YT)
        propose(ctx, action, (YOUTUBE,), platform="youtube", account="@chan", channel=NEWS_CHANNEL)
        apis.add_push_ok = False

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert "✅" in result and "❌" not in result and PUSH_FAILED_NOTE in result
        assert row(tx_db, YOUTUBE, YT) == (NEWS_CHANNEL, None, None)

    def test_youtube_push_success_has_no_note(self, apis, ctx, tx_db, guild):
        propose(ctx, "add", (YOUTUBE,), platform="youtube", account="@chan", channel=OK_CHANNEL)

        result = asyncio.run(confirm_proposal(guild, ctx.deps.proposal))

        assert PUSH_FAILED_NOTE not in result
        assert ("add_push", YT.id) in apis.calls
