"""用對話新增、修改、刪除社群推播（Twitch、YouTube、Twitter）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

import discord
from pydantic_ai import RunContext, Tool
from pydantic_ai.tools import ToolDefinition

from starDiscord.setting_changes import community
from starlib import notify_settings, runtime
from starlib.database import APIType
from starlib.notify_fields import COMMUNITY_SPECS, Fields, NotifySpec, fields_problem, parse_key
from starlib.notify_settings import AccountInfo, LookupFailure

from .. import off_loop
from ..deps import ChatDeps
from ..preview import preview
from ..proposal import ChangeItem, Permission, has_permission, permission_denied, propose

# 不用 `type` 敘述：那會讓 tool schema 的 enum 變成 $ref
Platform = Literal["twitch", "youtube", "twitter"]
Action = Literal["add", "update", "delete"]
CommunityKey = Literal["community:1", "community:2", "community:3", "community:4", "community:5"]

#: 單項預覽的長度；整則的總長由 `proposal.py` 控制
MESSAGE_PREVIEW = 100
PUSH_FAILED_NOTE = "YouTube 即時推播訂閱失敗"


def _summary(values: Mapping[str, Any]) -> str:
    """`頻道 / @身分組 / 自訂文字`；`values` 的 ID 是 int 或字串都可以。"""
    parts = [f"<#{values['channel_id']}>"]
    if values.get("role_id") is not None:
        parts.append(f"<@&{values['role_id']}>")
    if message := values.get("message"):
        parts.append(preview(message, MESSAGE_PREVIEW))
    return " / ".join(parts)


def _who(account: AccountInfo) -> str:
    return f"{account.display_name or account.username}（{account.username}）"


def _push_note(push: notify_settings.PushResult | None) -> str | None:
    return PUSH_FAILED_NOTE if push == "failed" else None


@dataclass(frozen=True, kw_only=True)
class CommunityAddChange(ChangeItem):
    """新增同一個帳號的多個種類是一項：任一種已存在就整項不套用。"""

    account: AccountInfo
    specs: tuple[NotifySpec, ...]
    values: Fields
    permission: Permission = "manage_channels"

    async def apply(self, guild: discord.Guild) -> str | None:
        return _push_note(await community.create(guild, self.account, self.specs, self.values))

    def render_current(self, current: dict[str, Any] | None) -> str:
        return "；".join(f"{parse_key(key).name} {_summary(row)}" for key, row in (current or {}).items())


@dataclass(frozen=True, kw_only=True)
class CommunityNotifyChange(ChangeItem):
    """修改或刪除一個（種類, 帳號）。"""

    account_id: str
    spec: NotifySpec
    original: Fields
    #: None 表示刪除
    values: Fields | None
    permission: Permission = "manage_channels"

    async def apply(self, guild: discord.Guild) -> str | None:
        if self.values is None:
            await community.remove(guild, self.spec, self.account_id, self.original)
            return None
        return _push_note(await community.update(guild, self.spec, self.account_id, self.values, self.original))

    def render_current(self, current: dict[str, Any] | None) -> str:
        return "已被刪除" if current is None else _summary(current)


def _parse_id(value: str | None) -> int | None:
    """tool 的 ID 參數；空字串與 None 回 None，不是數字丟 ValueError。"""
    if not value:
        return None
    if not value.isascii() or not value.isdigit():
        raise ValueError(value)
    return int(value)


def _typed(row: dict[str, str | None]) -> Fields:
    """`community.current` 的字串值轉回條件式寫入要的型別。"""
    return {name: value if name == "message" or value is None else int(value) for name, value in row.items()}


async def propose_community_notify(
    ctx: RunContext[ChatDeps],
    platform: Platform,
    account: str,
    types: list[CommunityKey],
    action: Action,
    channel_id: str | None,
    role_id: str | None,
    message: str | None,
) -> str:
    """提出新增、修改或刪除社群推播（開台、新影片、新貼文的通知），要等發話者按「確認」才會生效。

    Args:
        platform: 帳號所在的平台。
        account: 帳號名稱或網址，照發話者給的填。
        types: 通知種類鍵，必須屬於該平台；修改或刪除時發話者沒指定種類，就列出該平台全部種類。
        action: add 新增、update 修改、delete 刪除。
        channel_id: 頻道 ID，只填數字（訊息裡的 <#123> 填 123）。新增時必填，發話者沒提就先問；修改時 None 表示不變。
        role_id: 要 tag 的身分組 ID，只填數字（<@&123> 填 123）。修改時 None 表示不變，空字串表示取消 tag。
        message: 通知的自訂文字，Twitter 不支援。修改時 None 表示不變，空字串表示清除。
    """
    # 沒權限就不用花時間查平台；`propose` 仍會再檢查一次
    if not await has_permission(ctx.deps.bot, ctx.deps.speaker, "manage_channels"):
        return permission_denied("manage_channels")

    specs = tuple(parse_key(key) for key in dict.fromkeys(types))
    if not specs or any(spec.platform != community.PLATFORMS[platform] for spec in specs):
        return "通知種類要至少一種，而且要屬於指定的平台"
    if action != "delete" and message and not all(spec.has_message for spec in specs):
        return "Twitter 推播不支援自訂文字"
    try:
        channel, role = _parse_id(channel_id), _parse_id(role_id)
    except ValueError:
        return "頻道與身分組 ID 只能是數字；請發話者直接標記（mention）頻道或身分組"
    if action == "add" and channel is None:
        return "還不知道要發到哪個頻道，請發話者標記（mention）頻道"

    try:
        found = await off_loop(notify_settings.resolve_account, community.PLATFORMS[platform], account)
    except LookupFailure as e:
        if e.reason == "platform_unavailable":
            return "目前無法向平台查詢，請稍後再試"
        return f"找不到該帳號「{account}」，請發話者確認帳號名稱或網址"

    guild = ctx.deps.guild
    rows = {spec: await off_loop(community.current, guild.id, spec, found.id) for spec in specs}

    if action == "add":
        existing = [spec.name for spec, row in rows.items() if row is not None]
        if existing:
            return f"{_who(found)} 的 {'、'.join(existing)} 推播已經設定過，整項沒有加入提案"
        values: Fields = {"channel_id": channel, "role_id": role}
        if all(spec.has_message for spec in specs):
            values["message"] = message or None
        if (problem := fields_problem(guild, specs[0], values)) is not None:
            return problem[1]
        item = CommunityAddChange(
            key=f"community:add:{found.id}",
            label=f"{_who(found)} 的 {'、'.join(spec.name for spec in specs)} 推播",
            before=None,
            after=_summary(values),
            account=found,
            specs=specs,
            values=values,
        )
        return await propose(ctx, item)

    # 全部驗證完才加入提案，避免只加了一部分又回失敗原因
    items: list[CommunityNotifyChange] = []
    skipped: list[str] = []
    for spec, row in rows.items():
        if row is None:
            skipped.append(f"{_who(found)} 沒有設定 {spec.name} 推播")
            continue
        original = _typed(row)
        values = None
        if action == "update":
            values = dict(original)
            if channel is not None:
                values["channel_id"] = channel
            if role_id is not None:
                values["role_id"] = role
            if message is not None and spec.has_message:
                values["message"] = message or None
            if values == original:
                skipped.append(f"{spec.name} 推播的新值與目前相同，不需要修改")
                continue
            if (problem := fields_problem(guild, spec, values)) is not None:
                return problem[1]
        items.append(
            CommunityNotifyChange(
                key=f"{spec.key}:{found.id}",
                label=f"{_who(found)} 的 {spec.name} 推播",
                before=_summary(original),
                after=None if values is None else _summary(values),
                account_id=found.id,
                spec=spec,
                original=original,
                values=values,
            )
        )
    replies = list(dict.fromkeys([await propose(ctx, item) for item in items]))
    return "；".join(replies + skipped)


_DESCRIPTION = (
    "提出新增、修改或刪除社群推播（開台、新影片、新貼文的通知），要等發話者按「確認」才會生效。通知種類鍵："
    + "、".join(f"{spec.key} {spec.name}" for spec in COMMUNITY_SPECS)
)

#: 各平台查帳號用的憑證（`notify_settings` 的查詢 client）
_PLATFORM_CREDENTIALS: dict[Platform, tuple[APIType, int]] = {
    "twitch": (APIType.Twitch, 1),
    "youtube": (APIType.Google, 1),
    "twitter": (APIType.Rettiwt, 1),
}


async def _only_configured_platforms(ctx: RunContext[ChatDeps], tool_def: ToolDefinition) -> ToolDefinition | None:
    # 模型看不到未設定的平台，就不會挑它再呼叫失敗；全部都未設定時整個工具不提供
    platform_schema = tool_def.parameters_json_schema["properties"]["platform"]
    available = [p for p in platform_schema["enum"] if runtime.is_configured(*_PLATFORM_CREDENTIALS[p])]
    if not available:
        return None
    schema = {
        **tool_def.parameters_json_schema,
        "properties": {
            **tool_def.parameters_json_schema["properties"],
            "platform": {**platform_schema, "enum": available},
        },
    }
    return replace(tool_def, parameters_json_schema=schema)


TOOLS: list[Tool[ChatDeps]] = [
    Tool(propose_community_notify, takes_ctx=True, description=_DESCRIPTION, prepare=_only_configured_platforms)
]
