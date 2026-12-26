# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
import asyncio
import datetime
import functools
import logging
import sys
from collections.abc import Coroutine
from pathlib import Path

import discord
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from sentry_bootstrap import ai_context, ai_entry, format_private_exception, is_ai_private
from starlib import BotEmbed, runtime, sqldb
from starlib.database import APIType, NotifyChannelType, NotifyCommunityType
from starlib.exceptions import FeatureNotConfiguredError
from starlib.instance import (
    debug_guilds,
    debug_mode,
)
from starlib.instance import (
    dm_channel as dm_channel_id,
)
from starlib.instance import (
    error_report as error_report_id,
)
from starlib.instance import (
    feedback_channel as feedback_channel_id,
)
from starlib.instance import (
    mention_everyone_channel as mention_everyone_channel_id,
)
from starlib.instance import (
    mentioned_channel as mentioned_channel_id,
)
from starlib.instance import (
    report_channel as report_channel_id,
)
from starlib.messaging import get_bus
from starlib.settings import get_settings
from starlib.utils import nowtz

from . import scheduler_status

log = logging.getLogger(__name__)


def _ai_error_embed(ctx: discord.ApplicationContext, error: object) -> discord.Embed:
    """AI 對話的錯誤只送指令名稱、例外類別與程式位置：例外文字、參數與成員、伺服器、頻道都不帶。"""
    detail = format_private_exception(error) if isinstance(error, BaseException) else type(error).__name__
    embed = BotEmbed.general(name="AI 對話", title="❌錯誤回報")
    embed.add_field(name="錯誤位置", value=f"```\n{_truncate(detail)}```", inline=False)
    if ctx.command:
        embed.add_field(name="使用指令", value=f"```{ctx.command}```", inline=False)
    embed.timestamp = datetime.datetime.now()
    return embed


def _truncate(text: str, limit: int = 1000) -> str:
    """embed 欄位上限 1024 字，保留程式碼區塊標記的空間"""
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _command_mention(bot: discord.Bot, name: str) -> str:
    """已註冊指令的可點擊提及；指令不存在時退回純文字。"""
    command = bot.get_application_command(name)
    return command.mention if command else f"/{name}"


def _guard_ai_autocomplete(command: discord.ApplicationCommand) -> None:
    """AI 指令的自動完成整段放進 AI 情境。

    只標 autocomplete callback 不夠：py-cord 在 callback 回傳後才送出選項，整段又跑在沒人接例外的背景 task。
    """
    commands = command.walk_commands() if isinstance(command, discord.SlashCommandGroup) else [command]
    invoke = command.invoke_autocomplete_callback
    if getattr(invoke, "__ai_entry__", False) or not any(
        getattr(getattr(c, "callback", None), "__ai_entry__", False) for c in commands
    ):
        return
    marked = ai_entry(invoke)

    @functools.wraps(marked)
    async def guarded(ctx: discord.AutocompleteContext) -> None:
        try:
            await marked(ctx)
        except Exception:
            # 在這裡記完：往外丟只會由 asyncio 在情境外印出 task 的內容
            with ai_context():
                log.error("AI 指令的自動完成失敗", exc_info=True)

    command.invoke_autocomplete_callback = guarded


class DiscordBot(discord.Bot):
    _COG_PATH = Path("./starDiscord/cmds")

    def __init__(self, bot_code, rt: runtime.Runtime):
        super().__init__(owner_ids=get_settings().OWNER_IDS, intents=discord.Intents.all(), help_command=None)

        self.debug_mode = debug_mode
        self.bot_code = bot_code
        self.runtime = rt
        self.scheduler = AsyncIOScheduler()
        scheduler_status.install(self.scheduler)
        # 第一次 on_ready 的時間；gateway 重新 identify 時不覆寫
        self.started_at: datetime.datetime | None = None
        self.add_listener(self._record_started, "on_ready")

        if bot_code != "1":
            self.debug_guilds = debug_guilds

    async def _record_started(self) -> None:
        if self.started_at is None:
            self.started_at = nowtz()

    def run(self):
        token = self.runtime.db.get_access_token(APIType.Discord, int(self.bot_code)).access_token
        try:
            super().run(token)
        except discord.LoginFailure as exc:
            runtime.abort("Discord 登入被拒：bot token 無效", exc)

    async def on_application_command_auto_complete(
        self, interaction: discord.Interaction, command: discord.ApplicationCommand
    ) -> None:
        _guard_ai_autocomplete(command)
        await super().on_application_command_auto_complete(interaction, command)

    async def on_error(self, event_method: str, *args, **kwargs):
        # 事件監聽取用到未設定的外部服務：靜默略過，不回報
        if isinstance(sys.exc_info()[1], FeatureNotConfiguredError):
            log.debug("事件 %s 略過：功能未設定", event_method)
            return
        # py-cord 預設直接把 traceback 印到 stderr，含例外訊息
        if is_ai_private(exc := sys.exc_info()[1]):
            log.error("事件 %s 發生錯誤", event_method, exc_info=exc)
            return
        await super().on_error(event_method, *args, **kwargs)

    async def close(self):
        # 先停排程再關 session，避免關機途中觸發的定時任務打到已關閉的 HTTP session
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        # 趁 loop 還在跑時先關 bus，之後不再讀新事件。等 bot.run() 回傳、loop 已關閉才關，
        # 這段時間讀到的事件 handler 排不進 loop，bus 不 ack，留待下次啟動重送（見 docs/messaging-contract.md）；
        # 先關的好處是進行中的 handler 能正常跑完並 ack，不必重送。
        # close() 會阻塞，丟到 executor 避免卡住 loop（handler 需要 loop 才能結束）
        try:
            await self.loop.run_in_executor(None, get_bus().close)
        finally:
            await super().close()

    def submit(self, coro: Coroutine):
        """
        從其他 thread 將 coroutine 提交給主事件迴圈執行。
        回傳 asyncio.Future，可以透過 .result() 等待結果。
        """
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def load_all_extensions(self):
        for filepath in self._COG_PATH.glob("*.py"):
            self.load_extension(f"starDiscord.cmds.{filepath.stem}")

    @property
    def mention_owner(self):
        return " ".join(f"<@{owner_id}>" for owner_id in self.owner_ids or ())

    def _report_channel(self, channel_id: int | None, purpose: str) -> discord.abc.Messageable | None:
        """取得回報用頻道；頻道不存在時只記 log，回報失敗不應再引發例外。"""
        channel = self.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("找不到%s頻道，略過回報", purpose, extra={"channel_id": channel_id})
            return None
        return channel

    async def error(self, ctx: discord.ApplicationContext, error: str | Exception) -> None:
        error_report_channel = self._report_channel(error_report_id, "錯誤回報")
        if error_report_channel is None:
            return
        original = getattr(error, "original", error)
        if is_ai_private(original if isinstance(original, BaseException) else None):
            await error_report_channel.send(embed=_ai_error_embed(ctx, original))
            return
        embed = BotEmbed.general(name=str(ctx.author), icon_url=ctx.author.display_avatar.url, title="❌錯誤回報")
        embed.add_field(name="錯誤訊息", value=f"```py\n{_truncate(str(error))}```", inline=True)
        if ctx.command:
            embed.add_field(name="使用指令", value=f"```{ctx.command}```", inline=False)
            embed.add_field(name="參數", value=f"```{_truncate(str(ctx.selected_options))}```", inline=False)
        embed.add_field(name="使用者", value=f"{ctx.author}\n{ctx.author.id}", inline=False)
        embed.add_field(name="發生頻道", value=f"{ctx.channel}\n{ctx.channel.id}", inline=True)
        embed.add_field(name="發生群組", value=f"{ctx.guild}\n{ctx.guild.id}" if ctx.guild else "私訊", inline=True)
        embed.timestamp = datetime.datetime.now()

        await error_report_channel.send(embed=embed)

    async def report(self, msg: str, refer_msg: discord.Message | None = None):
        report_channel = self._report_channel(report_channel_id, "回報")
        if report_channel is None:
            return
        embed = BotEmbed.general(name="回報訊息")
        embed.add_field(name="訊息", value=_truncate(msg), inline=True)
        if refer_msg:
            embed.add_field(
                name="參考訊息", value=f"[{_truncate(refer_msg.content, 900)}]({refer_msg.jump_url})", inline=False
            )
            embed.add_field(name="訊息ID", value=refer_msg.id, inline=True)
            embed.add_field(name="來源頻道", value=f"{refer_msg.channel}\n{refer_msg.channel.id}", inline=True)
            embed.add_field(
                name="來源群組",
                value=f"{refer_msg.guild}\n{refer_msg.guild.id if refer_msg.guild else '無'}",
                inline=True,
            )
        else:
            embed.add_field(name="訊息ID", value="無", inline=True)

        await report_channel.send(embed=embed)

    async def feedback(self, ctx: discord.ApplicationContext, text: str):
        feedback_channel = self._report_channel(feedback_channel_id, "回饋")
        if feedback_channel is None:
            return
        embed = BotEmbed.general(
            name=str(ctx.author), icon_url=ctx.author.display_avatar.url, title="💬回饋訊息", description=text
        )
        embed.add_field(name="發送者", value=f"{ctx.author}\n{ctx.author.id}", inline=False)
        embed.add_field(name="來源頻道", value=f"{ctx.channel}\n{ctx.channel.id}", inline=True)
        if ctx.guild:
            embed.add_field(name="來源群組", value=f"{ctx.guild}\n{ctx.guild.id}", inline=True)
        embed.timestamp = nowtz()
        await feedback_channel.send(embed=embed)

    async def dm(self, msg: discord.Message):
        dm_channel = self._report_channel(dm_channel_id, "私訊紀錄")
        if dm_channel is None:
            return
        embed = BotEmbed.general(
            name=msg.author.name, icon_url=msg.author.display_avatar.url, title="💭私訊", description=msg.content
        )  # pyright: ignore[reportCallIssue]
        if msg.channel.recipient:
            embed.add_field(
                name="發送者",
                value=f"{msg.author}->{msg.channel.recipient}\n{msg.author.id}->{msg.channel.recipient.id}",
                inline=False,
            )
        else:
            embed.add_field(name="發送者", value=f"{msg.author}\n{msg.author.id}", inline=False)
        embed.set_footer(text=self.user.display_name, icon_url=self.user.display_avatar.url)
        embed.timestamp = msg.created_at
        await dm_channel.send(embed=embed)

    async def mentioned(self, msg: discord.Message):
        dm_channel = self._report_channel(mentioned_channel_id, "提及紀錄")
        if dm_channel is None:
            return
        embed = BotEmbed.general(
            name=msg.author,
            icon_url=msg.author.display_avatar.url,
            title="提及訊息",
            description=f"{msg.content}\n{msg.jump_url}",
        )
        embed.add_field(name="發送者", value=f"{msg.author}\n{msg.author.id}", inline=False)
        embed.add_field(name="來源頻道", value=f"{msg.channel}\n{msg.channel.id}", inline=True)
        embed.add_field(name="來源群組", value=f"{msg.guild}\n{msg.guild.id}" if msg.guild else "私訊", inline=True)
        embed.timestamp = msg.created_at
        await dm_channel.send(embed=embed)

    async def mention_everyone(self, msg: discord.Message):
        dm_channel = self.get_channel(mention_everyone_channel_id)
        embed = BotEmbed.general(
            name=msg.author,
            icon_url=msg.author.display_avatar.url,
            title="提及所有人訊息",
            description=f"{msg.content}\n{msg.jump_url}",
        )
        embed.add_field(name="發送者", value=f"{msg.author}\n{msg.author.id}", inline=False)
        embed.add_field(name="來源頻道", value=f"{msg.channel}\n{msg.channel.id}", inline=True)
        embed.add_field(name="來源群組", value=f"{msg.guild}\n{msg.guild.id}", inline=True)
        embed.timestamp = msg.created_at
        await dm_channel.send(embed=embed)

    async def send_notify_communities(
        self,
        embed: discord.Embed,
        notify_type: NotifyCommunityType,
        community_id: str,
        default_content: str | None = None,
        no_mention: bool = False,
        additional_content: str | None = None,
    ):
        """
        Sends notification messages to multiple Discord communities with embeds and role mentions.
        This method retrieves a list of guilds/channels configured to receive notifications for a specific
        community and notification type, then sends the notification message with an embed to each channel.
        Args:
            embed (discord.Embed): The Discord embed to include with the notification message.
            notify_type (NotifyCommunityType): The type of notification being sent.
            community_id (str): The ID of the community this notification is for.
            default_content (str, optional): Default text content to send if no custom message is configured.
                Defaults to None.
            no_mention (bool, optional): If True, disables role mentions in the message. Defaults to False.
            additional_content (str, optional): Extra content to append to the message. Defaults to None.
        Returns:
            None
        Raises:
            discord.Forbidden: When the bot lacks permissions to send messages to a channel.
                This exception is caught and logged as a warning.
        Note:
            - Additional content is appended with a newline separator if both text and additional_content exist
        """
        guilds = sqldb.get_notify_community_guild(notify_type, community_id)
        for guild_id, channel_id, role_id, message in guilds:
            channel = self.get_channel(channel_id)
            if channel:
                text = message or default_content
                role = channel.guild.get_role(role_id)
                if role and not no_mention:
                    text = f"{role.mention} {text}" if text is not None else f"{role.mention}"

                if additional_content:
                    text = additional_content if text is None else f"{text}\n{additional_content}"

                log.debug(
                    "send_notify_communities started",
                    extra={"guild_id": guild_id, "channel_id": channel_id, "text": text},
                )
                try:
                    await channel.send(text, embed=embed)
                except discord.Forbidden:
                    log.warning(
                        "NotifyCommunity: channel missing access",
                        extra={"notify_type": notify_type, "guild_id": guild_id, "channel_id": channel_id},
                    )
                except discord.HTTPException as e:
                    log.warning(
                        "NotifyCommunity: send failed: %s",
                        e,
                        extra={"notify_type": notify_type, "guild_id": guild_id, "channel_id": channel_id},
                    )
                await asyncio.sleep(0.5)
            else:
                log.warning(
                    "NotifyCommunity: channel not found",
                    extra={"notify_type": notify_type, "guild_id": guild_id, "channel_id": channel_id},
                )

    async def send_notify_channel(
        self, embed: discord.Embed, notify_type: NotifyChannelType, default_content: str | None = None
    ):
        notify_channels = sqldb.get_notify_channel_by_type(notify_type)
        for no_channel in notify_channels:
            channel = self.get_channel(no_channel.channel_id)
            if channel:
                role = channel.guild.get_role(no_channel.role_id)
                if role:
                    text = f"{default_content} {role.mention}" if default_content is not None else f"{role.mention}"
                else:
                    text = default_content

                try:
                    await channel.send(text, embed=embed)
                except discord.Forbidden:
                    log.warning(
                        "channel missing access",
                        extra={
                            "notify_type": notify_type,
                            "guild_id": no_channel.guild_id,
                            "channel_id": no_channel.channel_id,
                        },
                    )
                except discord.HTTPException as e:
                    log.warning(
                        "NotifyChannel: send failed: %s",
                        e,
                        extra={
                            "notify_type": notify_type,
                            "guild_id": no_channel.guild_id,
                            "channel_id": no_channel.channel_id,
                        },
                    )
                await asyncio.sleep(0.5)
            else:
                log.warning(
                    "channel not found",
                    extra={
                        "notify_type": notify_type,
                        "guild_id": no_channel.guild_id,
                        "channel_id": no_channel.channel_id,
                    },
                )

    async def edit_notify_channel(
        self, embed: discord.Embed | list[discord.Embed], notify_type: NotifyChannelType, default_content: str = None
    ):
        records = sqldb.get_notify_channel_by_type(notify_type)
        for i in records:
            channel = self.get_channel(i.channel_id)
            if channel:
                embeds = embed if isinstance(embed, list) else [embed]
                try:
                    msg = None
                    if channel.last_message_id is not None:
                        try:
                            msg = await channel.fetch_message(channel.last_message_id)
                        except discord.NotFound:
                            msg = None

                    if msg and msg.author == self.user:
                        await msg.edit(content=default_content, embeds=embeds)
                    else:
                        await channel.send(
                            embed=BotEmbed.simple(
                                "溫馨提醒",
                                "此為定時通知，請將我的訊息保持在此頻道的最新訊息，以免機器人找不到訊息而重複發送\n如果你想取消或重新設定這個通知，請使用 /channel set 指令",
                            )
                        )
                        await channel.send(default_content, embeds=embeds)
                except discord.HTTPException as e:
                    log.warning(
                        "NotifyChannel: edit failed: %s",
                        e,
                        extra={"notify_type": notify_type, "guild_id": i.guild_id, "channel_id": i.channel_id},
                    )
                await asyncio.sleep(0.5)

            else:
                log.warning(
                    "NotifyChannel: channel not found",
                    extra={"notify_type": notify_type, "guild_id": i.guild_id, "channel_id": i.channel_id},
                )

    def about_embed(self):
        embed = BotEmbed.bot(
            self,
            description=f"你好~我是星羽，你可以輸入 {_command_mention(self, 'help')} 來查看所有指令的用法\n\n希望我能在discord上幫助到你喔~\n有任何建議、需求、協助與合作可以使用 {_command_mention(self, 'feedback')} 指令\n\n支援伺服器：https://discord.gg/P4jqdcMxkH",
        )
        if maintainer := get_settings().MAINTAINER_NAME:
            embed.set_footer(text=f"此機器人由 {maintainer} 負責維護")
        return embed


# commands.Bot
# shard_count=1,
# command_prefix=commands.when_mentioned_or('b!'),
# command_prefix='b!',
# case_insensitive=True,
