"""W-04 指令懲處：/timeout、/kick、/ban、/warning add 走 punish，機器人與自己走保留路徑。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starDiscord.cmds import moderation as cmd
from starlib.moderation import PunishResult


def run(coro):
    return asyncio.run(coro)


def make_member(uid=10, bot=False):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.name, m.mention = uid, bot, "target", f"<@{uid}>"
    m.display_avatar = SimpleNamespace(url="http://x/a.png")
    m.timeout_for, m.kick, m.ban = AsyncMock(), AsyncMock(), AsyncMock()
    return m


def make_ctx(author_id=99):
    ctx = MagicMock()
    ctx.guild = MagicMock(spec=discord.Guild)
    ctx.guild.id = 1
    ctx.guild.members = []
    ctx.author = SimpleNamespace(id=author_id, name="admin", mention=f"<@{author_id}>")
    ctx.user = ctx.author
    ctx.defer, ctx.respond = AsyncMock(), AsyncMock()
    return ctx


@pytest.fixture
def env(monkeypatch):
    db = SimpleNamespace(add_warning=MagicMock(return_value=5))
    monkeypatch.setattr(cmd.sclient, "sqldb", db, raising=False)
    fake_punish = AsyncMock(return_value=PunishResult(ok=True, warning_id=7))
    monkeypatch.setattr(cmd, "punish", fake_punish)
    monkeypatch.setattr(cmd, "announcement", MagicMock(return_value={"content": "<@10>", "embed": discord.Embed()}))
    cog = cmd.moderation(MagicMock())
    return SimpleNamespace(db=db, punish=fake_punish, cog=cog)


def test_warning_add_rejects_bot_and_nonmember(env):
    env.cog.bot.is_owner = AsyncMock(return_value=False)
    ctx = make_ctx()
    run(env.cog.warning_add.callback(env.cog, ctx, make_member(bot=True), "r", False))
    run(env.cog.warning_add.callback(env.cog, ctx, make_member(uid=11), "r", False))
    env.punish.assert_not_awaited()
