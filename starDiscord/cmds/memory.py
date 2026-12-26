"""`/memory`：成員查看、刪除、關閉 bot 記得的關於自己的事與相處方式。

記憶是成員自己的資料：DM、未開放 AI 的伺服器、被 bot 擁有者封鎖的成員都能用，這裡不做任何開放檢查。
回應一律 ephemeral。
"""

import discord
from discord.commands import SlashCommandGroup

from sentry_bootstrap import ai_entry
from starlib import ChoiceList
from starlib.ai_chat import memory as ai_memory
from starlib.ai_chat import notices
from starlib.ai_chat.member_style import Item
from starlib.database import AIMemory

from ..ai_chat import off_loop
from ..extension import Cog_Extension
from ..uiElement.view import ConfirmView

NO_MEMORY = "目前沒有記憶"
NOT_FOUND = "找不到這條記憶"
SELF_ONLY = "記得的事只用在和你本人的對話"
#: embed description 的字數上限
_PAGE_LIMIT = 4096
#: autocomplete 選項的數量與名稱字數上限
_CHOICE_COUNT, _CHOICE_NAME = 25, 100
_STYLE_LABELS = {"address": "稱呼", "tone": "語氣", "joke": "梗"}
#: 相處方式選項值的開頭；事實記憶的值是純數字 ID
_STYLE_PREFIX = "s:"


def _source_name(bot: discord.Bot, guild_id: int) -> str:
    guild = bot.get_guild(guild_id)
    return guild.name if guild is not None else f"伺服器 {guild_id}"


def _style_text(item: Item) -> str:
    return f"{_STYLE_LABELS[item.kind]}：{item.text}"


@ai_entry
async def _memory_autocomplete(ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
    typed = (ctx.value or "").lower()
    user_id = ctx.interaction.user.id
    styles = await off_loop(ai_memory.styles_of, user_id)
    rows = await off_loop(ai_memory.list_for, user_id)
    choices = [(f"{_style_text(s)}（{_source_name(ctx.bot, s.guild_id)}）", s.ref) for s in styles]
    choices += [(r.content, str(r.id)) for r in rows]
    matched = [(name, value) for name, value in choices if typed in name.lower()]
    return [discord.OptionChoice(name=name[:_CHOICE_NAME], value=value) for name, value in matched[:_CHOICE_COUNT]]


def _pages(lines: list[str]) -> list[str]:
    pages = [lines[0]]
    for line in lines[1:]:
        if len(pages[-1]) + 1 + len(line) > _PAGE_LIMIT:
            pages.append(line)
        else:
            pages[-1] += f"\n{line}"
    return pages


class Memory(Cog_Extension):
    memory_cmd = SlashCommandGroup(
        "memory",
        "管理 AI 記得的關於你的事",
        name_localizations=ChoiceList.name("memory"),
        contexts={
            discord.InteractionContextType.guild,
            discord.InteractionContextType.bot_dm,
            discord.InteractionContextType.private_channel,
        },
    )

    def _line(self, row: AIMemory) -> str:
        return f"- {row.content}（來源：{_source_name(self.bot, row.source_guild_id)}）"

    def _style_line(self, item: Item) -> str:
        owner = "，bot 擁有者設定" if item.source == "owner" else ""
        return f"- 相處方式・{_style_text(item)}（來源：{_source_name(self.bot, item.guild_id)}{owner}）"

    @memory_cmd.command(description="查看 AI 記得的關於你的事", name_localizations=ChoiceList.name("memory_view"))
    @ai_entry
    async def view(self, ctx: discord.ApplicationContext):
        styles = await off_loop(ai_memory.styles_of, ctx.author.id)
        rows = await off_loop(ai_memory.list_for, ctx.author.id)
        footer = [SELF_ONLY, notices.TEXTS["log_retention"], notices.TEXTS["analysis_retention"]]
        lines = [*(self._style_line(s) for s in styles), *(self._line(r) for r in rows)]
        if not lines:
            await ctx.respond("".join([NO_MEMORY, *(f"\n-# {r}" for r in footer)]), ephemeral=True)
            return
        embeds = [discord.Embed(description=page) for page in _pages(lines)]
        embeds[0].title = "我記得的事"
        embeds[-1].set_footer(text="\n".join(footer))
        # 一則訊息的所有 embed 合計上限 6000 字，所以一則只放一個
        await ctx.respond(embed=embeds[0], ephemeral=True)
        for embed in embeds[1:]:
            await ctx.followup.send(embed=embed, ephemeral=True)

    @memory_cmd.command(description="刪除一條記憶", name_localizations=ChoiceList.name("memory_delete"))
    @ai_entry
    async def delete(
        self,
        ctx: discord.ApplicationContext,
        memory: discord.Option(str, description="要刪除的記憶", autocomplete=_memory_autocomplete),
    ):
        # autocomplete 只是建議，成員可以手打任意文字
        if memory.startswith(_STYLE_PREFIX):
            deleted = await off_loop(ai_memory.delete_style, ctx.author.id, memory)
        else:
            deleted = memory.isdecimal() and await off_loop(ai_memory.delete, ctx.author.id, int(memory))
        await ctx.respond("已刪除這條記憶" if deleted else NOT_FOUND, ephemeral=True)

    @memory_cmd.command(description="刪除全部記憶", name_localizations=ChoiceList.name("memory_clear"))
    @ai_entry
    async def clear(self, ctx: discord.ApplicationContext):
        user_id = ctx.author.id
        if not (await off_loop(ai_memory.list_for, user_id) or await off_loop(ai_memory.styles_of, user_id)):
            await ctx.respond(NO_MEMORY, ephemeral=True)
            return
        view = ConfirmView(ctx.author.id, confirm_label="全部刪除")
        await ctx.respond("確定要刪除全部記憶嗎？刪除後無法復原。", view=view, ephemeral=True)
        await view.wait()
        if view.confirmed:
            count = await off_loop(ai_memory.delete_all, ctx.author.id)
            await ctx.followup.send(f"已刪除 {count} 條記憶", ephemeral=True)
        else:
            await ctx.followup.send("已取消刪除", ephemeral=True)

    @memory_cmd.command(
        description="不再記新的事、不使用已記得的事，對話也不納入分析", name_localizations=ChoiceList.name("memory_off")
    )
    @ai_entry
    async def off(self, ctx: discord.ApplicationContext):
        await off_loop(ai_memory.set_disabled, ctx.author.id, True)
        await ctx.respond(
            "已關閉記憶。已記得的內容保留但不會使用，仍可查看與刪除；之後的對話也不納入分析。", ephemeral=True
        )

    @memory_cmd.command(description="恢復記憶功能", name_localizations=ChoiceList.name("memory_on"))
    @ai_entry
    async def on(self, ctx: discord.ApplicationContext):
        await off_loop(ai_memory.set_disabled, ctx.author.id, False)
        await ctx.respond("已開啟記憶", ephemeral=True)


def setup(bot):
    bot.add_cog(Memory(bot))
