"""A-18：`/mcserver panel` 與 AI 用同一份權限定義——`starDiscord.checks` 的 `is_mcserver_operator`、`mcserver_operator()`。

bot 擁有者由 `make_owner` 設定假 bot 的 `is_owner`，面板的 check 與 `is_mcserver_operator` 都跑真的判斷邏輯。
"""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands

from tests.ai_chat.fakes import make_bot, make_guild, make_member, make_owner

#: (伺服器層級 Manage Channels, bot 擁有者, 面板應該放行)
CASES = [
    (True, False, True),
    (False, True, True),
    (True, True, True),
    (False, False, False),
]


def member_for(bot, guild, manage_channels, owner):
    member = make_member(guild)
    member.guild_permissions = discord.Permissions(manage_channels=manage_channels)
    if owner:
        make_owner(bot, member)
    return member


def app_ctx(bot, member, guild):
    ctx = MagicMock(spec=discord.ApplicationContext)
    ctx.bot = bot
    ctx.author = member
    ctx.user = member
    ctx.guild = guild
    ctx.channel = MagicMock()
    ctx.channel.permissions_for = MagicMock(return_value=discord.Permissions.all())
    return ctx


async def passes(checks, ctx) -> bool:
    for check in checks:
        try:
            result = check(ctx)
            if inspect.isawaitable(result):
                result = await result
        except commands.CheckFailure, discord.ApplicationCommandError:
            return False
        if not result:
            return False
    return True


def panel_command():
    from starDiscord.cmds.owner import owner

    return owner.mcserver_panel


@pytest.mark.parametrize(("manage_channels", "owner", "expected"), CASES)
def test_is_mcserver_operator(manage_channels, owner, expected):
    from starDiscord.checks import is_mcserver_operator

    bot = make_bot()
    guild = make_guild(bot)
    member = member_for(bot, guild, manage_channels, owner)

    assert asyncio.run(is_mcserver_operator(bot, member)) is expected


@pytest.mark.parametrize(("manage_channels", "owner", "expected"), CASES)
def test_panel_permission_same_as_ai(manage_channels, owner, expected):
    from starDiscord.checks import is_mcserver_operator

    bot = make_bot()
    guild = make_guild(bot)
    member = member_for(bot, guild, manage_channels, owner)

    async def go():
        return await passes(panel_command().checks, app_ctx(bot, member, guild)), await is_mcserver_operator(
            bot, member
        )

    panel, ai = asyncio.run(go())

    assert panel is expected
    assert panel is ai


def test_channel_level_manage_channels_is_not_enough():
    """面板一直是伺服器層級 Manage Channels：只在頻道有權限的成員不算。"""
    from starDiscord.checks import is_mcserver_operator

    bot = make_bot()
    guild = make_guild(bot)
    member = member_for(bot, guild, False, False)

    async def go():
        return await passes(panel_command().checks, app_ctx(bot, member, guild)), await is_mcserver_operator(
            bot, member
        )

    assert asyncio.run(go()) == (False, False)


def test_mcserver_operator_check_rejects():
    from starDiscord.checks import mcserver_operator

    bot = make_bot()
    guild = make_guild(bot)
    member = member_for(bot, guild, False, False)
    check = mcserver_operator()
    predicate = check.predicate if hasattr(check, "predicate") else check(lambda: None).__commands_checks__[-1]

    async def go():
        result = predicate(app_ctx(bot, member, guild))
        return await result if inspect.isawaitable(result) else result

    with pytest.raises((commands.CheckFailure, discord.ApplicationCommandError)):
        asyncio.run(go())
