import discord
from discord.ext import commands

from starlib.instance import main_guild_id

from .bot import DiscordBot


class Cog_Extension(commands.Cog):
    def __init__(self, bot: DiscordBot):
        self.bot: DiscordBot = bot

    async def respond_main_guild(self, ctx: discord.ApplicationContext) -> discord.Guild | None:
        """取得主伺服器；沒有設定或 bot 不在其中時直接回覆使用者並回傳 None，呼叫端只要 return。"""
        guild_id = main_guild_id()
        if guild_id is None:
            await ctx.respond("未設定主伺服器")
            return None
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            await ctx.respond("找不到主伺服器")
        return guild
