"""用對話修改本伺服器的人格補充說明（`/ai persona` 的對話版）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import discord
from pydantic_ai import RunContext, Tool

from starDiscord.setting_changes.errors import SettingConflict
from starlib.ai_chat import persona

from .. import off_loop
from ..deps import ChatDeps
from ..proposal import NONE_MARK, ChangeItem, Permission, propose


@dataclass(frozen=True, kw_only=True)
class PersonaChange(ChangeItem):
    guild_id: int
    key: str = "persona"
    label: str = "AI 人格微調"
    permission: Permission = "manage_guild"

    async def apply(self, guild: discord.Guild) -> str | None:
        if await off_loop(persona.set_supplement_if, self.guild_id, self.before, self.after):
            return None
        current = await off_loop(persona.get_supplement, self.guild_id)
        raise SettingConflict(None if current is None else {"supplement": current})

    def render_current(self, current: dict[str, Any] | None) -> str:
        return NONE_MARK if current is None else current["supplement"]


async def propose_persona(ctx: RunContext[ChatDeps], text: str | None) -> str:
    """提出修改本伺服器的 AI 人格補充說明（例如對成員的稱呼、伺服器的梗），要等發話者按「確認」才會生效。

    Args:
        text: 新的補充說明全文，最多 500 字；None 表示清除補充說明。
    """
    if text is not None:
        problem = persona.validate_supplement(text)
        if problem is not None:
            return problem
        text = text.strip()
    guild_id = ctx.deps.guild.id
    original = await off_loop(persona.get_supplement, guild_id)
    if original == text:
        return "目前沒有補充說明，不需要清除" if text is None else "內容與目前的補充說明相同，不需要修改"
    return await propose(ctx, PersonaChange(guild_id=guild_id, before=original, after=text))


TOOLS: list[Tool[ChatDeps]] = [Tool(propose_persona, takes_ctx=True)]
