"""Discord 角色檢查與名單差異。"""

from dataclasses import dataclass

import discord

from starlib.cup_site import RoleIssue
from starlib.reaction_roles import dangerous_permissions, role_issue


def role_report_issue(guild: discord.Guild, role: discord.Role, reaction_role_ids: set[int]) -> RoleIssue | None:
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        return {"code": "unassignable", "message": "bot 缺少管理身分組的權限"}
    if problem := role_issue(guild, role):
        return {"code": "unassignable", "message": problem}
    if permissions := dangerous_permissions(role):
        return {"code": "dangerous", "message": f"身分組含管理權限（{', '.join(permissions)}）"}
    if role.id in reaction_role_ids:
        return {"code": "reaction_role", "message": "此身分組已用在反應身分組"}
    return None


@dataclass(frozen=True)
class RoleChange:
    discord_id: str
    role_id: str
    grant: bool


def plan(
    desired: dict[str, list[str]],
    members: dict[str, set[str]],
    issues: dict[str, RoleIssue | None],
    revocations_allowed: bool,
    previously_managed: frozenset[str] | set[str] = frozenset(),
) -> list[RoleChange]:
    changes = []
    effective = dict(desired)
    if revocations_allowed:
        effective.update({role_id: [] for role_id in sorted(previously_managed - desired.keys())})
    for role_id, eligible in effective.items():
        if role_id not in issues or issues[role_id] is not None:
            continue
        wanted = set(eligible)
        for discord_id, roles in members.items():
            if discord_id in wanted:
                if role_id not in roles:
                    changes.append(RoleChange(discord_id, role_id, grant=True))
            elif revocations_allowed and role_id in roles:
                changes.append(RoleChange(discord_id, role_id, grant=False))
    return changes
