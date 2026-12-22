"""杯賽同步驗收：從一輪同步或入群事件觀察假 Discord 與網站回報。"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from importlib.util import find_spec
from types import SimpleNamespace

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from tests.reaction_roles.dashboard_helpers import EVERYONE, ROLE_ABOVE, ROLE_MANAGED, ROLE_OK
from tests.reaction_roles.write_helpers import ROLE_ADMIN, ROLE_B, FakeGuild, FakeRole, http_error

PLAYER = 9100000000000101
SAME_ACCOUNT = 9100000000000102
OUTSIDER = 9100000000000103
BOT_MEMBER = 9100000000000104
NOT_JOINED = 9100000000000105
REASON = "大撈油水杯名單同步"


class FakeSite:
    def __init__(self, desired=None):
        self.online = True
        self.feed = {
            "season": {"id": 1, "name": "Fixture Cup", "seasonLabel": "第 1 屆"},
            "events": [],
            "teams": [],
            "individuals": [],
            "matches": [],
            "standings": [],
            "desiredRoles": desired or {},
            "revocationsAllowed": True,
            "siteUrl": "https://cup.example.test",
        }
        self.reports = []

    async def fetch_feed(self):
        if not self.online:
            from starlib.cup_site import CupSiteUnavailable

            raise CupSiteUnavailable("fixture offline")
        return deepcopy(self.feed)

    async def post_report(self, report):
        self.reports.append(deepcopy(report))


class Member:
    def __init__(self, guild, member_id, *, roles=(), bot=False):
        self.id = member_id
        self.guild = guild
        self.bot = bot
        self.roles = [guild.get_role(EVERYONE), *(guild.get_role(role_id) for role_id in roles)]
        self.audit = []
        self.reject = False
        guild.members.append(self)

    def get_role(self, role_id):
        return next((role for role in self.roles if role.id == role_id), None)

    async def add_roles(self, *roles, reason=None):
        if self.reject:
            raise http_error(403)
        for role in roles:
            self.roles.append(role)
            self.audit.append(("add", role.id, reason))

    async def remove_roles(self, *roles, reason=None):
        if self.reject:
            raise http_error(403)
        for role in roles:
            self.roles.remove(role)
            self.audit.append(("remove", role.id, reason))


class Guild(FakeGuild):
    def __init__(self):
        super().__init__()
        self.chunked = True
        self.members = []

    def get_member(self, member_id):
        return next((member for member in self.members if member.id == member_id), None)


class World:
    def __init__(self, desired=None):
        self.guild = Guild()
        self.site = FakeSite(desired)
        self.reaction_roles = []
        self.bot = SimpleNamespace(
            get_guild=lambda guild_id: self.guild if guild_id == self.guild.id else None,
            runtime=SimpleNamespace(db=SimpleNamespace(list_guild_reaction_roles=lambda _: self.reaction_roles)),
            scheduler=AsyncIOScheduler(),
        )
        self.cog = None
        if find_spec("starDiscord.cmds.cup_sync") is not None:
            from starDiscord.cmds.cup_sync import CupSync

            self.cog = CupSync(self.bot, self.guild.id, self.site)

    async def sync(self):
        if self.cog is not None:
            await self.cog.sync_once()

    async def join(self, member):
        if self.cog is not None:
            await self.cog.on_member_join(member)


def test_reconciles_roster_preserving_unmanaged_roles_and_bots():
    world = World({str(ROLE_OK): [str(PLAYER), str(SAME_ACCOUNT), str(NOT_JOINED)]})
    player = Member(world.guild, PLAYER)
    linked_account = Member(world.guild, SAME_ACCOUNT)
    outsider = Member(world.guild, OUTSIDER, roles=(ROLE_OK, ROLE_B))
    bot_member = Member(world.guild, BOT_MEMBER, roles=(ROLE_OK,), bot=True)

    async def scenario():
        await world.sync()
        assert player.audit == [("add", ROLE_OK, REASON)]
        assert linked_account.audit == [("add", ROLE_OK, REASON)]
        assert outsider.audit == [("remove", ROLE_OK, REASON)]
        assert outsider.get_role(ROLE_B)
        assert bot_member.get_role(ROLE_OK)
        assert bot_member.audit == []

        report = world.site.reports[-1]
        members = {int(entry["discordId"]): entry["roleIds"] for entry in report["members"]}
        assert set(members) == {PLAYER, SAME_ACCOUNT, OUTSIDER}
        assert str(ROLE_OK) in members[PLAYER]
        assert str(ROLE_OK) not in members[OUTSIDER]
        assert str(ROLE_B) in members[OUTSIDER]

        # 網站移除已退隊的人，原名單中的另一位成員仍然合格。
        world.site.feed["desiredRoles"][str(ROLE_OK)] = [str(SAME_ACCOUNT)]
        await world.sync()
        assert player.audit[-1] == ("remove", ROLE_OK, REASON)
        assert linked_account.audit == [("add", ROLE_OK, REASON)]

    asyncio.run(scenario())


def test_website_unavailable_preserves_roles_and_stale_feed_can_only_grant():
    world = World({str(ROLE_OK): [str(PLAYER)]})
    player = Member(world.guild, PLAYER)
    outsider = Member(world.guild, OUTSIDER, roles=(ROLE_OK,))

    async def scenario():
        world.site.online = False
        await world.sync()
        assert player.audit == outsider.audit == []
        assert world.site.reports == []

        world.site.online = True
        world.site.feed["revocationsAllowed"] = False
        await world.sync()
        assert player.audit == [("add", ROLE_OK, REASON)]
        assert outsider.audit == []

        world.site.feed["revocationsAllowed"] = True
        await world.sync()
        assert outsider.audit == [("remove", ROLE_OK, REASON)]

    asyncio.run(scenario())


def test_invalid_roles_are_reported_and_never_changed_after_configuration():
    restricted = (EVERYONE, ROLE_MANAGED, ROLE_ABOVE, ROLE_ADMIN, ROLE_B)
    world = World({str(role_id): [str(PLAYER)] for role_id in restricted})
    world.reaction_roles.append((object(), [SimpleNamespace(role_id=ROLE_B)]))
    player = Member(world.guild, PLAYER)
    outsider = Member(world.guild, OUTSIDER, roles=restricted[1:])

    async def scenario():
        await world.sync()
        assert player.audit == outsider.audit == []
        issues = {int(role["id"]): role["issue"] for role in world.site.reports[-1]["roles"]}
        assert {role_id: issues[role_id]["code"] if issues[role_id] else None for role_id in restricted} == {
            EVERYONE: "unassignable",
            ROLE_MANAGED: "unassignable",
            ROLE_ABOVE: "unassignable",
            ROLE_ADMIN: "dangerous",
            ROLE_B: "reaction_role",
        }
        assert issues[ROLE_OK] is None
        assert all(issues[role_id]["message"].strip() for role_id in restricted)

        world.guild.me.guild_permissions.manage_roles = False
        world.site.feed["desiredRoles"] = {str(ROLE_OK): [str(PLAYER)]}
        await world.sync()
        assert player.audit == outsider.audit == []
        assert {role["issue"]["code"] for role in world.site.reports[-1]["roles"]} == {"unassignable"}

    asyncio.run(scenario())


def test_join_event_grants_only_in_configured_guild_and_rechecks_role_safety():
    world = World({str(ROLE_OK): [str(PLAYER), str(SAME_ACCOUNT)], str(ROLE_B): [str(PLAYER)]})
    another_guild = Guild()
    another_guild.id += 1

    async def scenario():
        await world.sync()
        other = Member(another_guild, SAME_ACCOUNT)
        await world.join(other)
        assert other.audit == []

        # 同步後才被賦予危險權限，入群事件也應擋下。
        world.guild.role_map[ROLE_B] = FakeRole(ROLE_B, "遊戲", 6, manage_channels=True)
        player = Member(world.guild, PLAYER)
        await world.join(player)
        assert player.audit == [("add", ROLE_OK, REASON)]

    asyncio.run(scenario())


def test_one_discord_failure_does_not_prevent_other_grants_or_report():
    world = World({str(ROLE_OK): [str(PLAYER), str(SAME_ACCOUNT)]})
    rejected = Member(world.guild, PLAYER)
    rejected.reject = True
    allowed = Member(world.guild, SAME_ACCOUNT)

    asyncio.run(world.sync())

    assert rejected.get_role(ROLE_OK) is None
    assert allowed.get_role(ROLE_OK)
    members = {int(entry["discordId"]): entry["roleIds"] for entry in world.site.reports[-1]["members"]}
    assert str(ROLE_OK) not in members[PLAYER]
    assert str(ROLE_OK) in members[SAME_ACCOUNT]


def test_sync_is_scheduled_every_minute_without_concurrent_runs():
    jobs = World().bot.scheduler.get_jobs()

    assert len(jobs) == 1
    assert jobs[0].trigger.interval.total_seconds() == 60
    assert jobs[0].max_instances == 1
    assert jobs[0].coalesce is True


def test_role_reclassified_during_grant_is_not_revoked_and_report_shows_issue(monkeypatch):
    world = World({str(ROLE_OK): [str(PLAYER)]})
    player = Member(world.guild, PLAYER)
    outsider = Member(world.guild, OUTSIDER, roles=(ROLE_OK,))
    grant = player.add_roles

    async def grant_then_reclassify(*roles, reason=None):
        await grant(*roles, reason=reason)
        world.reaction_roles.append((object(), [SimpleNamespace(role_id=ROLE_OK)]))

    monkeypatch.setattr(player, "add_roles", grant_then_reclassify)

    asyncio.run(world.sync())

    assert player.audit == [("add", ROLE_OK, REASON)]
    assert outsider.audit == []
    assert outsider.get_role(ROLE_OK)
    assert world.site.reports
    reported_role = next(role for role in world.site.reports[-1]["roles"] if role["id"] == str(ROLE_OK))
    assert reported_role["issue"]["code"] == "reaction_role"
