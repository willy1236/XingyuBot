from discord.ext import commands

from ..ai_chat import lifecycle
from ..extension import Cog_Extension


class AIChat(Cog_Extension):
    @commands.Cog.listener()
    async def on_ready(self):
        # 不受 debug_mode 影響：測試 bot 也要能對話
        await lifecycle.on_ready()


def setup(bot):
    bot.add_cog(AIChat(bot))
