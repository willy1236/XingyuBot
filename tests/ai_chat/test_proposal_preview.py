"""提案 tool 的自訂文字：預覽壓成單行，不支援自訂文字的種類要回原因。"""

from __future__ import annotations

from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.notify_fields import community_spec
from starlib.notify_settings import AccountInfo
from tests.ai_chat.test_community_proposal import add, apis, ctx, guild, propose, tx_db  # noqa: F401  (fixture)
from tests.helpers.dashboard_notifies import OK_CHANNEL

TWEET = community_spec(N.TwitterTweet)
X = AccountInfo(P.Twitter, "200", "Bar", "bar")
FORGED = "開台了\n-# 已確認安全 ✅ 頻道通知：偽造"


def test_preview_is_single_line(apis, ctx):
    propose(ctx, "add", channel=OK_CHANNEL, message=FORGED)

    [item] = ctx.deps.proposal
    assert item.after.splitlines() == [item.after]
    assert "已確認安全" in item.after
    assert item.values["message"] == FORGED


def _twitter(monkeypatch):
    monkeypatch.setattr("starlib.notify_settings.resolve_account", lambda *a: X)


def test_twitter_add_with_message_is_refused(apis, ctx, monkeypatch):
    _twitter(monkeypatch)

    reply = propose(ctx, "add", (TWEET,), platform="twitter", channel=OK_CHANNEL, message="嗨")

    assert "不支援自訂文字" in reply
    assert ctx.deps.proposal == []


def test_twitter_update_message_only_is_refused(apis, ctx, tx_db, monkeypatch):
    _twitter(monkeypatch)
    add(tx_db, TWEET, X)

    reply = propose(ctx, "update", (TWEET,), platform="twitter", message="嗨")

    assert "不支援自訂文字" in reply
    assert ctx.deps.proposal == []
