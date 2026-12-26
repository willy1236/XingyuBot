import discord
from discord.commands import SlashCommandGroup
from discord.ext import commands

from sentry_bootstrap import ai_entry
from starlib import ChoiceList
from starlib.ai_chat import access
from starlib.ai_chat import persona as ai_persona

from ..ai_chat import lifecycle, off_loop
from ..extension import Cog_Extension

NOT_ENABLED = "本伺服器未開放 AI"
NO_PERMISSION = "權限不足：需要伺服器的「管理伺服器」權限"


async def _deny_reason(ctx: discord.ApplicationContext) -> str | None:
    """`/ai` 指令共用的檢查：先看伺服器是否開放 AI，再看伺服器層級的 Manage Server。

    不用 `has_guild_permissions` decorator：decorator 會先於本體執行，順序會反過來。
    """
    if not access.guild_enabled(ctx.guild.id):
        return NOT_ENABLED
    if not ctx.author.guild_permissions.manage_guild:
        return NO_PERMISSION
    return None


class AIChat(Cog_Extension):
    ai_cmd = SlashCommandGroup(
        "ai",
        "AI 對話相關指令",
        name_localizations=ChoiceList.name("ai"),
        contexts={discord.InteractionContextType.guild},
    )
    persona_cmd = ai_cmd.create_subgroup(
        "persona", "本伺服器的人格補充說明", name_localizations=ChoiceList.name("ai_persona")
    )

    @commands.Cog.listener()
    async def on_ready(self):
        # 不受 debug_mode 影響：測試 bot 也要能對話
        await lifecycle.on_ready()

    @persona_cmd.command(
        description="查看本伺服器的人格補充說明", name_localizations=ChoiceList.name("ai_persona_view")
    )
    @ai_entry
    async def view(self, ctx: discord.ApplicationContext):
        if reason := await _deny_reason(ctx):
            await ctx.respond(reason, ephemeral=True)
            return
        supplement = await off_loop(ai_persona.get_supplement, ctx.guild.id)
        if supplement is None:
            await ctx.respond("本伺服器還沒有設定補充說明", ephemeral=True)
        else:
            await ctx.respond(f"本伺服器的補充說明：\n{supplement}", ephemeral=True)

    @persona_cmd.command(
        description="設定本伺服器的人格補充說明（覆寫原本的內容）", name_localizations=ChoiceList.name("ai_persona_set")
    )
    @ai_entry
    async def set(
        self,
        ctx: discord.ApplicationContext,
        text: discord.Option(str, description=f"補充說明，{ai_persona.MAX_SUPPLEMENT} 字以內"),
    ):
        if reason := await _deny_reason(ctx):
            await ctx.respond(reason, ephemeral=True)
            return
        # 長度與空白一律經 validate_supplement（與 A-07 的對話路徑相同），參數不另設 max_length
        if reason := ai_persona.validate_supplement(text):
            await ctx.respond(reason, ephemeral=True)
            return
        await off_loop(ai_persona.set_supplement, ctx.guild.id, text)
        await ctx.respond(f"已更新本伺服器的補充說明：\n{text.strip()}", ephemeral=True)

    @persona_cmd.command(
        description="清除本伺服器的人格補充說明", name_localizations=ChoiceList.name("ai_persona_clear")
    )
    @ai_entry
    async def clear(self, ctx: discord.ApplicationContext):
        if reason := await _deny_reason(ctx):
            await ctx.respond(reason, ephemeral=True)
            return
        await off_loop(ai_persona.set_supplement, ctx.guild.id, None)
        await ctx.respond("已清除本伺服器的補充說明，恢復成只有共用的角色設定", ephemeral=True)


def setup(bot):
    bot.add_cog(AIChat(bot))
