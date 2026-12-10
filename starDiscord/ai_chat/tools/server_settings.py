"""用對話修改本伺服器的語音時數統計與自動禁言（`/server setting` 的對話版）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import discord
from pydantic_ai import RunContext, Tool

from starDiscord.setting_changes import server_settings
from starDiscord.setting_changes.errors import SettingError
from starlib.auto_timeout import moderate_members_issue
from starlib.utils import format_seconds

from .. import off_loop
from ..deps import ChatDeps
from ..proposal import ChangeItem, Permission, propose

_LABELS = {
    "voice_time_counter": "語音時數統計",
    "auto_timeout_enabled": "自動禁言",
    "auto_timeout_times": "自動禁言警告次數",
    "auto_timeout_seconds": "自動禁言時長",
}


def _show(setting: str, value: bool | int) -> str:
    if setting == "auto_timeout_times":
        return f"{value} 次"
    if setting == "auto_timeout_seconds":
        return format_seconds(value)
    return "開啟" if value else "關閉"


@dataclass(frozen=True, kw_only=True)
class ServerSettingChange(ChangeItem):
    setting: str
    value: bool | int
    original: bool | int
    permission: Permission = "manage_guild"

    async def apply(self, guild: discord.Guild) -> str | None:
        await server_settings.save(guild, {self.setting: self.value}, {self.setting: self.original})
        return None

    def render_current(self, current: dict[str, Any] | None) -> str:
        assert current is not None  # 基本設定沒有「刪除」，衝突時一定帶目前的值
        return _show(self.setting, current[self.setting])


async def propose_server_settings(
    ctx: RunContext[ChatDeps],
    voice_time_counter: bool | None,
    auto_timeout_enabled: bool | None,
    auto_timeout_times: int | None,
    auto_timeout_seconds: int | None,
) -> str:
    """提出修改本伺服器的語音時數統計或警告累計自動禁言，要等發話者按「確認」才會生效。只填要改的項目，其他給 None。

    Args:
        voice_time_counter: 是否統計成員的語音時數。
        auto_timeout_enabled: 警告累計到指定次數時是否自動禁言。
        auto_timeout_times: 累計幾次警告自動禁言，1～20。
        auto_timeout_seconds: 自動禁言的秒數，要是整分鐘，60（1 分鐘）～604800（7 天）。
    """
    given = {
        "voice_time_counter": voice_time_counter,
        "auto_timeout_enabled": auto_timeout_enabled,
        "auto_timeout_times": auto_timeout_times,
        "auto_timeout_seconds": auto_timeout_seconds,
    }
    guild = ctx.deps.guild
    original = await off_loop(server_settings.current, guild.id)
    values = {k: v for k, v in given.items() if v is not None}
    changes = {k: v for k, v in values.items() if original[k] != v}
    if values and not changes:
        return "指定的值與目前的設定相同，不需要修改"
    try:
        server_settings.validate(changes, original)
    except SettingError as e:
        return e.reason

    replies = []
    for setting, value in changes.items():
        issue = moderate_members_issue(guild) if setting == "auto_timeout_enabled" and value else None
        item = ServerSettingChange(
            key=f"server_setting:{setting}",
            label=_LABELS[setting],
            before=_show(setting, original[setting]),
            after=_show(setting, value),
            notes=() if issue is None else (f"缺少 {issue.permission}：{issue.consequence}",),
            setting=setting,
            value=value,
            original=original[setting],
        )
        replies.append(await propose(ctx, item))
    # 各項權限相同，回覆通常只有一種
    return "；".join(dict.fromkeys(replies))


TOOLS: list[Tool[ChatDeps]] = [Tool(propose_server_settings, takes_ctx=True)]
