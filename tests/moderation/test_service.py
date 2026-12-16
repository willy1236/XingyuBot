"""S-03 懲處服務：執行、寫紀錄、公告與稽核原因。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib import moderation
from starlib.database import WarningType
from starlib.moderation import AutoTimeoutResult, announcement, punish, register_after_warning


def run(coro):
    return asyncio.run(coro)


def http_error(cls=discord.HTTPException):
    status = {discord.Forbidden: 403, discord.NotFound: 404}.get(cls, 500)
    return cls(SimpleNamespace(status=status, reason="x"), "boom")


def make_member(uid=10, bot=False, name="target"):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.name, m.mention = uid, bot, name, f"<@{uid}>"
    m.timeout_for, m.kick = AsyncMock(), AsyncMock()
    return m


def make_user(uid=10, bot=False):
    u = MagicMock(spec=discord.User)
    u.id, u.bot, u.name, u.mention = uid, bot, "outsider", f"<@{uid}>"
    return u


def make_guild(member=None):
    g = MagicMock(spec=discord.Guild)
    g.id = 1
    g.ban, g.fetch_ban = AsyncMock(), AsyncMock(side_effect=http_error(discord.NotFound))
    g.get_member = MagicMock(return_value=member)
    g.text_channels = []
    return g


@pytest.fixture
def db(monkeypatch):
    fake = SimpleNamespace(add_warning=MagicMock(return_value=77), get_warning=MagicMock())
    monkeypatch.setattr(moderation.sclient, "sqldb", fake, raising=False)
    register_after_warning(None)
    yield fake
    register_after_warning(None)


ACTOR = SimpleNamespace(id=99, name="admin", mention="<@99>")
HOUR = timedelta(hours=1)


@pytest.mark.parametrize(("kind", "cross_guild"), [(WarningType.Warning, False), (WarningType.Ban, True)])
def test_success_writes_one_record(db, kind, cross_guild):
    member = make_member()
    res = run(
        punish(
            make_guild(member), kind, member, ACTOR, "r", cross_guild=cross_guild, duration=HOUR, via_dashboard=False
        )
    )
    assert res.ok and res.warning_id == 77
    db.add_warning.assert_called_once()
    args, kwargs = db.add_warning.call_args
    assert args[1] == kind and args[2] == 99 and args[3] == 1
    assert args[4].tzinfo is not None
    assert kwargs["guild_only"] is (not cross_guild)
    assert (args[6] == HOUR) is (kind == WarningType.Timeout)


@pytest.mark.parametrize(("kind", "who"), [(WarningType.Timeout, "bot"), (WarningType.Ban, "self")])
def test_bot_or_self_target_is_blocked(db, kind, who):
    member = make_member(uid=99 if who == "self" else 10, bot=who == "bot")
    guild = make_guild(member)
    called = []

    async def hook(guild, target, warning_id):
        called.append(1)

    register_after_warning(hook)
    res = run(punish(guild, kind, member, ACTOR, "r", cross_guild=True, duration=HOUR, via_dashboard=False))
    assert not res.ok and res.error and res.warning_id is None and called == []
    member.kick.assert_not_awaited()
    member.timeout_for.assert_not_awaited()
    guild.ban.assert_not_awaited()
    guild.fetch_ban.assert_not_awaited()
    db.add_warning.assert_not_called()


@pytest.mark.parametrize(
    ("cls", "kind"), [(discord.Forbidden, WarningType.Ban), (discord.HTTPException, WarningType.Timeout)]
)
def test_discord_failure_writes_nothing(db, cls, kind):
    member = make_member()
    member.timeout_for.side_effect = member.kick.side_effect = http_error(cls)
    guild = make_guild(member)
    guild.ban.side_effect = http_error(cls)
    res = run(punish(guild, kind, member, ACTOR, "r", cross_guild=False, duration=HOUR, via_dashboard=False))
    assert not res.ok and res.error and res.warning_id is None
    db.add_warning.assert_not_called()


def test_already_banned_is_success_without_record(db):
    guild = make_guild()
    guild.fetch_ban = AsyncMock(return_value=object())
    res = run(punish(guild, WarningType.Ban, make_user(), ACTOR, "r", cross_guild=False, via_dashboard=False))
    assert res.ok and res.already and res.warning_id is None
    guild.ban.assert_not_awaited()
    db.add_warning.assert_not_called()


def test_timeout_duration_limits(db):
    member = make_member()
    kw = dict(cross_guild=False, via_dashboard=False)
    ok = run(punish(make_guild(member), WarningType.Timeout, member, ACTOR, "r", duration=timedelta(days=7), **kw))
    over = run(
        punish(make_guild(member), WarningType.Timeout, member, ACTOR, "r", duration=timedelta(days=7, seconds=1), **kw)
    )
    none = run(punish(make_guild(member), WarningType.Timeout, member, ACTOR, "r", **kw))
    assert ok.ok and not over.ok and not none.ok
    assert member.timeout_for.await_count == 1


def test_timeout_delete_messages_counts_skipped(db):
    member = make_member()
    guild = make_guild(member)
    full = SimpleNamespace(view_channel=True, read_message_history=True, manage_messages=True)
    good = MagicMock()
    good.permissions_for.return_value = full
    good.purge = AsyncMock(return_value=[1, 2, 3])
    denied = MagicMock()
    denied.permissions_for.return_value = SimpleNamespace(
        view_channel=True, read_message_history=True, manage_messages=False
    )
    broken = MagicMock()
    broken.permissions_for.return_value = full
    broken.purge = AsyncMock(side_effect=http_error(discord.Forbidden))
    guild.text_channels = [good, denied, broken]
    res = run(
        punish(
            guild,
            WarningType.Timeout,
            member,
            ACTOR,
            "r",
            cross_guild=False,
            duration=HOUR,
            delete_message_seconds=120,
            via_dashboard=False,
        )
    )
    assert res.deleted_summary == "最近 120 秒內全伺服器共刪除 3 則（略過 2 個頻道）"
    assert good.purge.await_args.kwargs["limit"] == 50


def test_hook_exception_becomes_error_result_and_keeps_record(db):
    async def hook(guild, target, warning_id):
        raise RuntimeError("bad")

    register_after_warning(hook)
    member = make_member()
    res = run(
        punish(make_guild(member), WarningType.Warning, member, ACTOR, "r", cross_guild=False, via_dashboard=False)
    )
    assert res.ok and res.warning_id == 77
    assert not res.auto_timeout.ok and "bad" in res.auto_timeout.error


def test_announcement_mentions_target_and_has_record_embed(db, monkeypatch):
    embed = discord.Embed(description="編號：77")
    row = MagicMock()
    row.embed.return_value = embed
    db.get_warning.return_value = row
    monkeypatch.setattr(moderation.sclient, "bot", object(), raising=False)
    res = moderation.PunishResult(
        ok=True, warning_id=77, deleted_summary="已刪 3 則", auto_timeout=AutoTimeoutResult(ok=True, duration=HOUR)
    )
    data = announcement(res, make_member(), ACTOR)
    assert data["content"] == "<@10>"
    assert data["embed"] is embed and "77" in embed.description
    assert [f.name for f in embed.fields] == ["訊息刪除", "自動禁言"]
    am = data["allowed_mentions"]
    assert am.everyone is False and am.roles is False and [u.id for u in am.users] == [10]
    db.get_warning.assert_called_once_with(77)


def test_record_write_failure_keeps_ok_and_skips_hook(db):
    called = []

    async def hook(guild, target, warning_id):
        called.append(1)

    register_after_warning(hook)
    db.add_warning.side_effect = RuntimeError("db down")
    member = make_member()
    res = run(
        punish(make_guild(member), WarningType.Warning, member, ACTOR, "r", cross_guild=False, via_dashboard=False)
    )
    assert res.ok and res.warning_id is None and "紀錄寫入失敗" in res.error
    assert res.auto_timeout is None and called == []
    kick = run(punish(make_guild(member), WarningType.Kick, member, ACTOR, "r", cross_guild=False, via_dashboard=False))
    assert kick.ok and kick.warning_id is None
    member.kick.assert_awaited_once()
