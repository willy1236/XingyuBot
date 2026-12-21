"""杯賽退場驗收：網站換屆或取消對應後，角色收回一次並跨 bot 重啟補做。"""

from __future__ import annotations

import asyncio
from inspect import signature
from types import SimpleNamespace

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from starDiscord.cmds.cup_sync import CupSync
from tests.reaction_roles.dashboard_helpers import ROLE_OK
from tests.reaction_roles.write_helpers import ROLE_B
from tests.test_cup_sync import OUTSIDER, PLAYER, REASON, FakeSite, Guild, Member


class MemoryManagedRoles:
    def __init__(self):
        self.guilds = {}

    def list_cup_managed_roles(self, guild_id):
        return self.guilds.get(guild_id, set()).copy()

    def replace_cup_managed_roles(self, guild_id, role_ids):
        self.guilds[guild_id] = set(role_ids)


class World:
    def __init__(self, repository=None, *, guild_id=None):
        self.guild = Guild()
        if guild_id is not None:
            self.guild.id = guild_id
        self.site = FakeSite({str(ROLE_OK): [str(PLAYER)], str(ROLE_B): [str(OUTSIDER)]})
        self.repository = MemoryManagedRoles() if repository is None else repository
        self.reaction_roles = []
        self.bot = SimpleNamespace(
            get_guild=lambda guild_id: self.guild if guild_id == self.guild.id else None,
            runtime=SimpleNamespace(db=SimpleNamespace(list_guild_reaction_roles=lambda _: self.reaction_roles)),
        )
        self.player = Member(self.guild, PLAYER)
        self.outsider = Member(self.guild, OUTSIDER)
        self.restart()

    def restart(self):
        self.bot.scheduler = AsyncIOScheduler()
        options = {}
        if "managed_roles" in signature(CupSync).parameters:
            options["managed_roles"] = self.repository
        self.sync = CupSync(self.bot, self.guild.id, self.site, **options)

    def remembered(self):
        read = getattr(self.repository, "list_cup_managed_roles", None)
        return read(self.guild.id) if read else set()


def test_switch_season_retires_old_role_once_and_reconciles_reused_role():
    world = World()
    retired = world.guild.get_role(ROLE_OK)

    async def scenario():
        await world.sync.sync_once()
        assert world.player.get_role(ROLE_OK)
        assert world.outsider.get_role(ROLE_B)
        world.player.roles.append(world.guild.get_role(ROLE_B))

        world.site.feed["season"]["id"] += 1
        world.site.feed["desiredRoles"] = {str(ROLE_B): [str(OUTSIDER)]}
        await world.sync.sync_once()
        assert world.player.get_role(ROLE_OK) is None
        assert world.player.get_role(ROLE_B) is None
        assert world.outsider.audit == [("add", ROLE_B, REASON)]
        assert world.remembered() == {ROLE_B}

        world.player.roles.append(retired)
        await world.sync.sync_once()
        assert world.player.get_role(ROLE_OK)
        assert world.player.audit.count(("remove", ROLE_OK, REASON)) == 1

    asyncio.run(scenario())


def test_no_current_season_after_restart_retires_all_roles_from_persisted_guild_only():
    from starlib import sqldb

    world = World(sqldb, guild_id=9100000000007501)
    other = World(sqldb, guild_id=9100000000007502)
    other.site.feed["desiredRoles"] = {str(ROLE_OK): [str(PLAYER)]}

    async def scenario():
        await world.sync.sync_once()
        await other.sync.sync_once()
        assert world.remembered() == {ROLE_OK, ROLE_B}
        assert other.remembered() == {ROLE_OK}

        world.restart()
        world.site.feed["season"] = None
        world.site.feed["desiredRoles"] = {}
        await world.sync.sync_once()
        assert world.player.audit[-1] == ("remove", ROLE_OK, REASON)
        assert world.outsider.audit[-1] == ("remove", ROLE_B, REASON)
        assert world.remembered() == set()
        assert other.remembered() == {ROLE_OK}

    asyncio.run(scenario())


def test_replacing_role_grants_replacement_and_retires_old_role():
    world = World()
    world.site.feed["desiredRoles"] = {str(ROLE_OK): [str(PLAYER)]}

    async def scenario():
        await world.sync.sync_once()
        world.site.feed["desiredRoles"] = {str(ROLE_B): [str(PLAYER)]}
        await world.sync.sync_once()

        assert world.player.get_role(ROLE_OK) is None
        assert world.player.get_role(ROLE_B)
        assert set(world.player.audit) == {
            ("add", ROLE_OK, REASON),
            ("remove", ROLE_OK, REASON),
            ("add", ROLE_B, REASON),
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("outage", ["website", "identity"])
def test_outage_preserves_previous_managed_set_and_defers_retirement_until_recovery(outage):
    world = World()
    world.site.feed["desiredRoles"] = {str(ROLE_OK): [str(PLAYER)]}

    async def scenario():
        await world.sync.sync_once()
        world.site.feed["desiredRoles"] = {str(ROLE_B): [str(PLAYER)]}
        world.site.online = outage != "website"
        world.site.feed["revocationsAllowed"] = outage != "identity"
        await world.sync.sync_once()
        assert world.player.audit == [("add", ROLE_OK, REASON)]
        assert world.remembered() == {ROLE_OK}

        world.site.online = True
        world.site.feed["revocationsAllowed"] = True
        await world.sync.sync_once()
        assert world.player.get_role(ROLE_OK) is None
        assert world.player.get_role(ROLE_B)
        assert world.remembered() == {ROLE_B}

    asyncio.run(scenario())


@pytest.mark.parametrize("problem", ["permission", "hierarchy", "dangerous", "reaction", "api"])
def test_retirement_failure_stays_pending_and_retries_after_blocker_clears(problem):
    world = World()

    async def scenario():
        await world.sync.sync_once()
        world.site.feed["desiredRoles"] = {str(ROLE_B): [str(OUTSIDER)]}
        role = world.guild.get_role(ROLE_OK)
        bot_top = world.guild.me.top_role
        original_position = role.position
        if problem == "permission":
            world.guild.me.guild_permissions.manage_roles = False
        elif problem == "hierarchy":
            role.position = bot_top.position
        elif problem == "dangerous":
            role.permissions.manage_channels = True
        elif problem == "reaction":
            world.reaction_roles.append((object(), [SimpleNamespace(role_id=ROLE_OK)]))
        else:
            world.player.reject = True

        await world.sync.sync_once()
        assert world.player.audit == [("add", ROLE_OK, REASON)]
        assert world.remembered() == {ROLE_OK, ROLE_B}

        world.guild.me.guild_permissions.manage_roles = True
        role.position = original_position
        role.permissions.manage_channels = False
        world.reaction_roles.clear()
        world.player.reject = False
        world.restart()
        await world.sync.sync_once()
        assert world.player.audit[-1] == ("remove", ROLE_OK, REASON)
        assert world.remembered() == {ROLE_B}

    asyncio.run(scenario())
