"""將網站名單同步到賽事 Discord 群。"""

import asyncio
import logging
from time import monotonic
from typing import Protocol

import discord

from starlib.cup_roles import RoleChange, plan, role_report_issue
from starlib.cup_site import CupFeed, CupSite, CupSiteUnavailable, HttpCupSite, RoleReport
from starlib.settings import get_settings

log = logging.getLogger(__name__)
AUDIT_REASON = "大撈油水杯名單同步"
JOB_ID = "cup-role-sync"
INTERVAL_SECONDS = 60


class ManagedRoleStore(Protocol):
    def list_cup_managed_roles(self, guild_id: int) -> set[int]: ...
    def replace_cup_managed_roles(self, guild_id: int, role_ids: set[int]) -> None: ...


class CupSync(discord.Cog):
    def __init__(self, bot, guild_id: int, site: CupSite, managed_roles: ManagedRoleStore | None = None):
        self.bot = bot
        self.guild_id = guild_id
        self.site = site
        self._managed_roles = managed_roles
        self._join_desired: dict[str, list[str]] = {}
        self.last_feed: CupFeed | None = None
        self._join_feed_expires = 0.0
        self._lock = asyncio.Lock()
        self.bot.scheduler.add_job(
            self.sync_once, "interval", id=JOB_ID, seconds=INTERVAL_SECONDS, max_instances=1, coalesce=True
        )

    def cog_unload(self):
        self.bot.scheduler.remove_job(JOB_ID)

    def _reaction_role_ids(self) -> set[int]:
        records = self.bot.runtime.db.list_guild_reaction_roles(self.guild_id)
        return {option.role_id for _, options in records for option in options}

    @staticmethod
    def _role_report(guild: discord.Guild, reaction_role_ids: set[int]) -> list[RoleReport]:
        return [
            {
                "id": str(role.id),
                "name": role.name,
                "color": role.color.value,
                "position": role.position,
                "issue": role_report_issue(guild, role, reaction_role_ids),
            }
            for role in sorted(guild.roles, key=lambda role: (role.position, -role.id), reverse=True)
        ]

    @staticmethod
    def _members(guild: discord.Guild) -> dict[str, set[str]]:
        return {str(member.id): {str(role.id) for role in member.roles} for member in guild.members if not member.bot}

    async def _apply(
        self,
        guild: discord.Guild,
        changes: list[RoleChange],
        members: dict[str, set[str]],
    ) -> set[str]:
        failed: set[str] = set()
        for change in changes:
            reaction_role_ids = self._reaction_role_ids()
            role = guild.get_role(int(change.role_id))
            if role is None:
                continue
            if guild.unavailable or role_report_issue(guild, role, reaction_role_ids):
                failed.add(change.role_id)
                continue
            member = guild.get_member(int(change.discord_id))
            if member is None or member.bot:
                continue
            try:
                if change.grant:
                    await member.add_roles(role, reason=AUDIT_REASON)
                    members[change.discord_id].add(change.role_id)
                else:
                    await member.remove_roles(role, reason=AUDIT_REASON)
                    members[change.discord_id].discard(change.role_id)
            except discord.HTTPException:
                failed.add(change.role_id)
                log.warning("大撈油水杯身分組操作失敗，角色 %s，發放 %s", change.role_id, change.grant, exc_info=True)
        return failed

    async def sync_once(self):
        async with self._lock:
            self._join_feed_expires = 0
            guild = self.bot.get_guild(self.guild_id)
            if guild is None or guild.unavailable or not guild.chunked:
                return
            try:
                feed = await self.site.fetch_feed()
            except CupSiteUnavailable:
                log.warning("賽事網站暫時連不上，略過身分組同步")
                return
            reaction_role_ids = self._reaction_role_ids()
            roles = self._role_report(guild, reaction_role_ids)
            members = self._members(guild)
            issues = {role["id"]: role["issue"] for role in roles}
            desired = feed["desiredRoles"]
            can_revoke = feed["revocationsAllowed"]
            store = self._managed_roles
            previous = {str(role_id) for role_id in store.list_cup_managed_roles(guild.id)} if store else set()
            recorded = previous | desired.keys()
            if store and can_revoke and recorded != previous:
                # Discord 與資料庫無法共用 transaction。先記下新角色，發放後中斷也能在退場時補收。
                store.replace_cup_managed_roles(guild.id, {int(role_id) for role_id in recorded})
            if store and not can_revoke:
                # 暫停新角色的首次發放，才能在無法確認資格時保持追蹤清單不變。
                desired = {role_id: holders for role_id, holders in desired.items() if role_id in previous}

            changes = plan(desired, members, issues, can_revoke, previous)
            failed = await self._apply(guild, changes, members)
            if guild.unavailable or not guild.chunked:
                return
            roles = self._role_report(guild, self._reaction_role_ids())
            if store and can_revoke:
                blocked = {role_id for role_id, issue in issues.items() if issue is not None}
                blocked.update(role["id"] for role in roles if role["issue"] is not None)
                existing = {role["id"] for role in roles}
                pending = (previous - desired.keys()) & existing & (failed | blocked)
                retained = desired.keys() | pending
                if retained != recorded:
                    store.replace_cup_managed_roles(guild.id, {int(role_id) for role_id in retained})
            self.last_feed = feed
            self._join_desired = desired
            self._join_feed_expires = monotonic() + INTERVAL_SECONDS * 2
            try:
                await self.site.post_report(
                    {
                        "roles": roles,
                        "members": [
                            {"discordId": member_id, "roleIds": sorted(role_ids)}
                            for member_id, role_ids in members.items()
                        ],
                    }
                )
            except CupSiteUnavailable:
                log.warning("賽事網站暫時連不上，Discord 身分組回報未送達")

    @discord.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        if guild.id != self.guild_id or member.bot or guild.unavailable:
            return
        async with self._lock:
            if self.last_feed is None or monotonic() >= self._join_feed_expires:
                return
            reaction_role_ids = self._reaction_role_ids()
            roles = self._role_report(guild, reaction_role_ids)
            issues = {role["id"]: role["issue"] for role in roles}
            members = {str(member.id): {str(role.id) for role in member.roles}}
            changes = plan(self._join_desired, members, issues, False)
            await self._apply(guild, changes, members)


def setup(bot):
    settings = get_settings()
    required = ("CUP_SITE_URL", "CUP_SITE_TOKEN", "CUP_GUILD_ID")
    missing = [key for key in required if not getattr(settings, key)]
    if missing:
        log.warning("大撈油水杯 Discord 整合已關閉，缺少設定 %s", ", ".join(missing))
        return
    site = HttpCupSite(settings.CUP_SITE_URL, settings.CUP_SITE_TOKEN)
    bot.add_cog(CupSync(bot, settings.CUP_GUILD_ID, site, managed_roles=bot.runtime.db))
