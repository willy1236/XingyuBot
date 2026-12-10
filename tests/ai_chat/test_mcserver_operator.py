"""A-18：`/mcserver panel` 與 AI 用同一份權限定義——`starDiscord.checks` 的 `is_mcserver_operator`、`mcserver_operator()`。

權限等級經 `privileges` fixture 替換 `starDiscord.checks` 的 `resolve_identity`／`privilege_of`，
面板的 check 與 `is_mcserver_operator` 都跑真的判斷邏輯。
"""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands

from starlib.database import PrivilegeLevel
from tests.ai_chat.fakes import make_bot, make_guild, make_member

#: (伺服器層級 Manage Channels, 權限等級, 身分服務連不上, 面板應該放行)
CASES = [
    (True, PrivilegeLevel.User, False, True),
    (False, PrivilegeLevel.Level2, False, True),
    (False, PrivilegeLevel.Level3, False, True),
    (True, PrivilegeLevel.Level2, False, True),
    (False, PrivilegeLevel.Level1, False, False),
    (False, PrivilegeLevel.User, False, False),
    (False, PrivilegeLevel.User, True, False),
    (True, PrivilegeLevel.User, True, True),
]


def member_for(guild, privileges, manage_channels, level, unavailable):
    member = make_member(guild)
    member.guild_permissions = discord.Permissions(manage_channels=manage_channels)
    privileges.levels[member.id] = level
    if unavailable:
        privileges.unavailable.add(member.id)
    return member


def app_ctx(member, guild):
    ctx = MagicMock(spec=discord.ApplicationContext)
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


@pytest.mark.parametrize(("manage_channels", "level", "unavailable", "expected"), CASES)
def test_is_mcserver_operator(privileges, manage_channels, level, unavailable, expected):
    from starDiscord.checks import is_mcserver_operator

    guild = make_guild(make_bot())
    member = member_for(guild, privileges, manage_channels, level, unavailable)

    assert asyncio.run(is_mcserver_operator(member)) is expected


@pytest.mark.parametrize(("manage_channels", "level", "unavailable", "expected"), CASES)
def test_panel_permission_unchanged_and_same_as_ai(privileges, manage_channels, level, unavailable, expected):
    from starDiscord.checks import is_mcserver_operator

    guild = make_guild(make_bot())
    member = member_for(guild, privileges, manage_channels, level, unavailable)

    async def go():
        return await passes(panel_command().checks, app_ctx(member, guild)), await is_mcserver_operator(member)

    panel, ai = asyncio.run(go())

    assert panel is expected
    assert panel is ai


def test_channel_level_manage_channels_is_not_enough(privileges):
    """面板一直是伺服器層級 Manage Channels：只在頻道有權限的成員不算。"""
    from starDiscord.checks import is_mcserver_operator

    guild = make_guild(make_bot())
    member = member_for(guild, privileges, False, PrivilegeLevel.User, False)

    async def go():
        return await passes(panel_command().checks, app_ctx(member, guild)), await is_mcserver_operator(member)

    assert asyncio.run(go()) == (False, False)


def test_mcserver_operator_check_raises_check_failure(privileges):
    from starDiscord.checks import mcserver_operator

    guild = make_guild(make_bot())
    member = member_for(guild, privileges, False, PrivilegeLevel.User, False)
    check = mcserver_operator()
    predicate = check.predicate if hasattr(check, "predicate") else check(lambda: None).__commands_checks__[-1]

    async def go():
        result = predicate(app_ctx(member, guild))
        return await result if inspect.isawaitable(result) else result

    with pytest.raises((commands.CheckFailure, discord.ApplicationCommandError)):
        asyncio.run(go())


def test_has_privilege(privileges):
    from starDiscord.checks import has_privilege

    privileges.levels[1] = PrivilegeLevel.Level2
    privileges.levels[2] = PrivilegeLevel.Level1
    privileges.unavailable.add(3)

    async def go():
        return [await has_privilege(uid, PrivilegeLevel.Level2) for uid in (1, 2, 3, 4)]

    assert asyncio.run(go()) == [True, False, False, False]
