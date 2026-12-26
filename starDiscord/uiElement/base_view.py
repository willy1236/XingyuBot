import logging

import discord

from sentry_bootstrap import is_ai_private
from starlib.exceptions import FeatureNotConfiguredError

log = logging.getLogger(__name__)


class BaseView(discord.ui.View):
    """所有 View 的基底：按鈕或選單取用到未設定的外部服務時，只回覆操作者。"""

    async def on_error(self, error: Exception, item: discord.ui.Item, interaction: discord.Interaction):
        if not isinstance(error, FeatureNotConfiguredError):
            # py-cord 預設直接把 traceback 印到 stderr，含例外訊息
            if is_ai_private(error):
                log.error("View 發生錯誤", exc_info=error)
                return
            return await super().on_error(error, item, interaction)
        if interaction.response.is_done():
            await interaction.followup.send(error.message, ephemeral=True)
        else:
            await interaction.response.send_message(error.message, ephemeral=True)
