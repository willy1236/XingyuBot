"""用對話新增、修改、刪除頻道通知。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

import discord
from pydantic import Field
from pydantic_ai import RunContext, Tool

from starDiscord.setting_changes import notify_channels
from starlib.notify_fields import CHANNEL_SPECS, Fields, NotifySpec, field_names, fields_problem

from .. import off_loop
from ..deps import ChatDeps
from ..proposal import NONE_MARK, ChangeItem, Permission, propose

_SPECS = {spec.key: spec for spec in CHANNEL_SPECS}
#: 提案上自訂文字最多顯示的字數：兩項新舊值加起來仍放得進 embed 說明的 4096 字
_MESSAGE_PREVIEW = 300

_DESCRIPTION = "\n".join(
    [
        "提出新增、修改或刪除本伺服器的頻道通知，要等發話者按「確認」才會生效。",
        "頻道與身分組的 ID 只能取自對話裡的 <#ID>、<@&ID>；成員只打名稱沒有提及時，請對方用 # 或 @ 提及，不要猜 ID。",
        "通知種類（鍵：名稱，可設定的欄位）：",
        *(
            f"- {s.key}：{s.name}（頻道{'、身分組' if s.has_role else ''}{'、自訂文字' if s.has_message else ''}）"
            for s in CHANNEL_SPECS
        ),
    ]
)


def _typed(current: dict[str, str | None]) -> Fields:
    return {k: v if v is None or k == "message" else int(v) for k, v in current.items()}


def _describe(fields: Fields | dict[str, str | None]) -> str:
    parts = [f"<#{fields['channel_id']}>"]
    if (role_id := fields.get("role_id")) is not None:
        parts.append(f"<@&{role_id}>")
    if (message := fields.get("message")) is not None:
        line = " ".join(str(message).split())
        parts.append(line if len(line) <= _MESSAGE_PREVIEW else line[:_MESSAGE_PREVIEW] + "…")
    return " / ".join(parts)


@dataclass(frozen=True, kw_only=True)
class NotifyChannelChange(ChangeItem):
    spec: NotifySpec
    original: Fields | None
    #: None 表示刪除
    values: Fields | None
    permission: Permission = "manage_channels"

    async def apply(self, guild: discord.Guild) -> str | None:
        if self.values is not None:
            await notify_channels.save(guild, self.spec, self.values, self.original)
        else:
            assert self.original is not None
            await notify_channels.remove(guild, self.spec, self.original)
        return None

    def render_current(self, current: dict[str, Any] | None) -> str:
        return NONE_MARK if current is None else _describe(current)


def _change(spec: NotifySpec, original: Fields | None, values: Fields | None) -> NotifyChannelChange:
    return NotifyChannelChange(
        key=spec.key,
        label=f"頻道通知：{spec.name}",
        before=None if original is None else _describe(original),
        after=None if values is None else _describe(values),
        spec=spec,
        original=original,
        values=values,
    )


async def propose_channel_notify(
    ctx: RunContext[ChatDeps],
    notify_type: Annotated[str, Field(json_schema_extra={"enum": list(_SPECS)})],
    channel_id: str | None = None,
    role_id: str | None = None,
    message: str | None = None,
    delete: bool = False,
) -> str:
    """提出頻道通知的變更。

    Args:
        notify_type: 通知種類的鍵。
        channel_id: 發送通知的頻道 ID（只填數字）；修改時 None 表示保留原頻道。
        role_id: 通知時 tag 的身分組 ID（只填數字）；None 表示保留原值，空字串表示不 tag。
        message: 自訂通知文字；None 表示保留原值，空字串表示清除。
        delete: True 表示刪除這個種類的通知，其他參數不使用。
    """
    spec = _SPECS.get(notify_type)
    if spec is None:
        return "沒有這種頻道通知"
    current = await off_loop(notify_channels.current, ctx.deps.guild.id, spec)
    original = None if current is None else _typed(current)

    if delete:
        if original is None:
            return f"目前沒有設定「{spec.name}」通知，不需要刪除"
        return await propose(ctx, _change(spec, original, None))

    values: Fields = dict(original) if original is not None else dict.fromkeys(field_names(spec))
    for name, label, raw in (("channel_id", "頻道", channel_id), ("role_id", "身分組", role_id)):
        # 頻道不能清除，空字串當成沒指定
        if raw is None or (raw == "" and name == "channel_id"):
            continue
        if raw and name not in values:
            return f"「{spec.name}」通知不支援設定{label}"
        if raw and not (raw.isascii() and raw.isdigit()):
            return f"{label} ID 必須是數字，請成員直接提及{label}"
        if name in values:
            values[name] = int(raw) if raw else None
    if message is not None:
        if message and "message" not in values:
            return f"「{spec.name}」通知不支援自訂文字"
        if "message" in values:
            values["message"] = message or None

    if values["channel_id"] is None:
        return "新增頻道通知需要指定頻道，請發話者用 # 提及頻道"
    if values == original:
        return "內容與目前的設定相同，不需要修改"
    if (problem := fields_problem(ctx.deps.guild, spec, values)) is not None:
        return problem[1]
    return await propose(ctx, _change(spec, original, values))


TOOLS: list[Tool[ChatDeps]] = [Tool(propose_channel_notify, takes_ctx=True, description=_DESCRIPTION)]
