"""用對話設定、移除本伺服器的動態語音大廳。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import discord
from pydantic_ai import RunContext, Tool

from starDiscord.setting_changes import dynamic_voice
from starDiscord.setting_changes.errors import SettingError
from starlib.dynamic_voice import lobby_permission_issues, normalize_room_template

from .. import off_loop
from ..deps import ChatDeps
from ..proposal import NONE_MARK, ChangeItem, Permission, propose


def _describe(lobby: dict[str, Any]) -> str:
    return f"<#{lobby['channel_id']}>（樣板：{lobby['template'] or '未設定'}）"


@dataclass(frozen=True, kw_only=True)
class DynamicVoiceChange(ChangeItem):
    #: 提案當下的大廳；None 表示當時沒有
    original: dict[str, str | None] | None
    #: 要寫入的大廳；None 表示移除
    values: dict[str, str | None] | None
    key: str = "dynamic_voice"
    label: str = "動態語音大廳"
    permission: Permission = "manage_channels"

    async def apply(self, guild: discord.Guild) -> str | None:
        if self.values is not None:
            await dynamic_voice.save(guild, self.values, self.original)
        else:
            assert self.original is not None  # 沒有大廳時 tool 不會提出移除
            await dynamic_voice.remove(guild, self.original)
        return None

    def render_current(self, current: dict[str, Any] | None) -> str:
        return NONE_MARK if current is None else _describe(current)


async def propose_dynamic_voice(
    ctx: RunContext[ChatDeps], channel_id: str | None, template: str | None, delete: bool
) -> str:
    """提出設定、修改或移除本伺服器的動態語音大廳（成員進入後自動開一間語音房），要等發話者按「確認」才會生效。

    Args:
        channel_id: 當作大廳的語音頻道 ID；None 表示沿用目前的大廳頻道。
        template: 開房時的房名樣板，`{member}` 代表進入者的名稱；None 表示沿用目前樣板，空字串表示清除樣板。
        delete: True 表示移除大廳，此時忽略另外兩個參數。
    """
    guild = ctx.deps.guild
    original = await off_loop(dynamic_voice.current, guild.id)

    if delete:
        if original is None:
            return "目前沒有設定動態語音大廳，不需要移除"
        change = DynamicVoiceChange(original=original, values=None, before=_describe(original), after=None)
        return await propose(ctx, change)

    if channel_id is not None:
        try:
            channel_id = str(int(channel_id))
        except ValueError:
            return "頻道 ID 格式錯誤"
    elif original is None:
        return "目前沒有動態語音大廳，要先指定當作大廳的語音頻道"
    else:
        channel_id = original["channel_id"]

    if template is not None:
        template = normalize_room_template(template)
    elif original is not None:
        template = original["template"]
    values = {"channel_id": channel_id, "template": template}
    if values == original:
        return "內容與目前的設定相同，不需要修改"

    lobby_id = int(values["channel_id"])  # pyright: ignore[reportArgumentType]
    try:
        dynamic_voice.check_template(template)
        dynamic_voice.check_lobby(guild, lobby_id)
    except SettingError as e:
        return e.reason

    channel = guild.get_channel(lobby_id)
    assert isinstance(channel, discord.VoiceChannel)  # check_lobby 已確認
    return await propose(
        ctx,
        DynamicVoiceChange(
            original=original,
            values=values,
            before=None if original is None else _describe(original),
            after=_describe(values),
            notes=tuple(f"缺少 {i.permission}：{i.consequence}" for i in lobby_permission_issues(channel)),
        ),
    )


TOOLS: list[Tool[ChatDeps]] = [Tool(propose_dynamic_voice, takes_ctx=True)]
