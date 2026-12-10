import asyncio
import logging
import re
from datetime import datetime, timedelta

import discord
from discord.ext import commands

from starlib import BotEmbed, guild_membership, sclient
from starlib.database import NotifyChannelType
from starlib.instance import *
from starlib.message_content import from_message, to_json
from starlib.messaging import get_bus
from starlib.utils import nowtz

from ..ai_chat.pipeline import handle_message
from ..extension import Cog_Extension
from ..ticket_channel import restore_ticket_views
from ..uiElement.view import PollView, ReactionRoleView, TicketLobbyView, reply_poll_gone

log = logging.getLogger(__name__)


def _tracks_membership(bot) -> bool:
    """只有正式的主 bot 記伺服器加入、離開；測試用的 bot 共用資料庫時不混進紀錄。"""
    return bot.bot_code == "1" and not bot.debug_mode


#: 保留背景 task 的參照，避免執行中被回收
_background_tasks: set[asyncio.Task] = set()

#: 投票按鈕的 custom_id（見 view.py 的各個 Poll*Button），第一個群組是 poll_id。`poll_` 開頭的有兩種，所以整串比對
POLL_BUTTON_ID = re.compile(r"^(?:poll_(\d+)_\d+|poll_result_(\d+)|end_poll_(\d+)|vote_canenl_(\d+)|vote_now_(\d+))$")


def poll_id_of_button(custom_id: str | None) -> int | None:
    """投票按鈕的 custom_id 對應的 poll_id；不是投票按鈕時為 None"""
    m = POLL_BUTTON_ID.match(custom_id or "")
    return int(next(g for g in m.groups() if g)) if m else None


keywords = {}

ai_access_guilds: list[int] = happycamp_guild + debug_guilds

guild_registration = sclient.sqldb.get_raw_registrations() if sclient.sqldb else {}


def check_registration(member: discord.Member):
    earlest = nowtz()
    earlest_guildid = None
    guild_list = guild_registration.keys()
    for guild in member.mutual_guilds:
        if guild.id in guild_list:
            join_time = guild.get_member(member.id).joined_at

            if join_time and join_time < earlest:
                earlest = join_time
                earlest_guildid = guild.id
    return earlest_guildid


def check_event_stage(vc: discord.VoiceState):
    return vc.channel and vc.channel.category and vc.channel.category.id == 1097158160709591130


def get_playing_ow2(member: discord.Member):
    if member.voice.channel.id != 703617778095095958:
        for activity in member.activities:
            if activity.name == "Overwatch 2":
                return True
    return False


def get_guildid(before: discord.VoiceState, after: discord.VoiceState):
    if before.channel:
        return before.channel.guild.id
    elif after.channel:
        return after.channel.guild.id
    return


def check_spam(message: discord.Message, user_id: int):
    return message.author.id == user_id


def load_poll_views(bot, sqldb, now: datetime) -> None:
    """載入進行中的投票：有截止時間的重排程（已到期的 10 秒後補結算），其餘超過 30 天的結算並更新訊息"""
    for poll in sqldb.get_active_polls():
        view = PollView(poll, sqldb=sqldb, bot=bot)
        if poll.deadline is not None:
            # 有 deadline 的投票不套 30 天規則：到期結算本來就在 30 天內
            bot.add_view(view, message_id=poll.message_id)
            view.schedule_end()
            log.debug("Loaded poll with deadline", extra={"poll_id": poll.poll_id})
        elif now - poll.created_at > timedelta(days=30):
            task = asyncio.create_task(view.finish())
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            log.debug("Ending poll", extra={"poll_id": poll.poll_id})
        else:
            bot.add_view(view, message_id=poll.message_id)
            log.debug("Loaded poll", extra={"poll_id": poll.poll_id})


async def load_reaction_role_views(bot, sqldb) -> None:
    """載入反應身分組的 view。頻道或訊息已不存在時只略過 add_view，不刪紀錄（由後台處理失效）。

    紀錄還沒有 content_json 且訊息讀得到時，用 from_message 回填；多 embed 或附件的維持 null。
    """
    for react_message in sqldb.get_reaction_role_message_all():
        log.debug("Loading reaction role message", extra={"message_id": react_message.message_id})
        channel = bot.get_channel(react_message.channel_id)
        if not channel:
            log.debug("Skipped reaction role message: channel gone", extra={"message_id": react_message.message_id})
            continue
        assert isinstance(channel, discord.abc.Messageable)
        message = None
        try:
            message = await channel.fetch_message(react_message.message_id)
            await asyncio.sleep(1)
        except discord.errors.NotFound:
            log.debug("Skipped reaction role message: message gone", extra={"message_id": react_message.message_id})
            continue
        except discord.errors.HTTPException:
            # 缺權限等讀不到的情況無法判斷訊息是否還在，照常載入 view，只是不回填內容
            log.warning("Cannot fetch reaction role message", extra={"message_id": react_message.message_id})

        if message is not None and react_message.content_json is None:
            content, reason = from_message(message)
            if content is not None:
                sqldb.set_reaction_role_content(react_message.message_id, to_json(content))
            else:
                log.debug(
                    "Reaction role content not backfilled",
                    extra={"message_id": react_message.message_id, "reason": reason},
                )

        react_roles = sqldb.get_reaction_roles_by_message(react_message.message_id)
        bot.add_view(ReactionRoleView(react_message.message_id, react_roles), message_id=react_message.message_id)
        log.debug("Loaded reaction role message", extra={"message_id": react_message.message_id})


class event(Cog_Extension):
    @commands.Cog.listener()
    async def on_ready(self):
        bot = self.bot

        # 開始消費其他 process 送來的事件；on_ready 可能觸發多次，start 冪等
        get_bus().start("discord")

        # 補記離線期間錯過的加入、離開；第一次啟動時把目前的伺服器補成加入紀錄
        if _tracks_membership(bot):
            try:
                guild_membership.sync(bot.guilds)
            except Exception:
                log.exception("guild membership sync failed")

        now = nowtz()
        if bot.bot_code == "1" and not bot.debug_mode:
            # 移除過期邀請
            invites = await bot.get_guild(happycamp_guild[0]).invites()
            days_7 = timedelta(days=7)
            for invite in invites:
                if (
                    not invite.expires_at
                    and not invite.scheduled_event
                    and invite.uses == 0
                    and invite.created_at
                    and now - invite.created_at > days_7
                ):
                    await invite.delete()
                    await asyncio.sleep(1)

        # 投票介面
        load_poll_views(bot, sclient.sqldb, now)

        # 反應身分組
        await load_reaction_role_views(bot, sclient.sqldb)
        # 動態語音
        dynamic_voice_ids = sclient.sqldb.get_all_dynamic_voice()
        if dynamic_voice_ids:
            removed_ids = []
            for id in dynamic_voice_ids:
                channel = bot.get_channel(id)
                if not channel:
                    removed_ids.append(id)
                elif not channel.members:
                    try:
                        await channel.delete(reason="動態語音：移除")
                    except discord.NotFound:
                        removed_ids.append(id)  # 已被刪除，視同清掉
                    except discord.Forbidden:
                        # 刪不掉的留著紀錄（可到網頁清除），不中斷其他房間與後續步驟
                        log.warning("No permission to delete dynamic voice channel", extra={"channel_id": id})
                    else:
                        removed_ids.append(id)

            log.warning("Dynamic voice channels not found and deleted", extra={"removed_ids": removed_ids})
            sclient.sqldb.batch_remove_dynamic_voice(removed_ids)

        # 私人頻道大廳
        ticket_lobbys = sclient.sqldb.get_all_ticket_lobbys()
        for lobby in ticket_lobbys:
            log.debug("Loading ticket lobby", extra={"channel_id": lobby.channel_id})
            channel = bot.get_channel(lobby.channel_id)
            if channel:
                assert isinstance(channel, discord.abc.Messageable)
                try:
                    message = await channel.fetch_message(lobby.message_id)
                    await asyncio.sleep(1)
                except discord.errors.NotFound:
                    message = channel.get_partial_message(lobby.message_id)
            else:
                message = None

            if message:
                bot.add_view(
                    TicketLobbyView(channel.id, lobby.button_label, lobby.button_emoji), message_id=lobby.message_id
                )
                log.debug("Loaded ticket lobby", extra={"channel_id": lobby.channel_id})
            else:
                # 大廳頻道不在了：保留紀錄，後台會標示失效，由管理員重新選頻道或移除大廳
                log.warning("Ticket lobby channel not found", extra={"channel_id": lobby.channel_id})

        # 私人頻道（含已鎖定）：載入操作按鈕，置頂訊息還是舊按鈕的換成新的
        await restore_ticket_views(bot)

        # Bot status
        log.info(">> Bot online <<", extra={"bot_name": bot.user.name, "py-cord_version": discord.__version__})
        if bot.debug_mode:
            await bot.change_presence(activity=discord.CustomActivity(name="開發模式啟用中"), status=discord.Status.dnd)
            log.info("Development mode: On")
        else:
            activity_name = sclient.sqldb.get_bot_activity(bot.bot_code)
            await bot.change_presence(activity=discord.CustomActivity(name=activity_name), status=discord.Status.online)

        cog_path = bot._COG_PATH
        total_cog_files = len([f for f in cog_path.iterdir() if f.is_file() and f.suffix == ".py"])
        if total_cog_files == len(bot.cogs):
            log.info(">> Cogs all loaded <<")
        else:
            log.warning("Cogs not all loaded", extra={"loaded": len(bot.cogs), "total": total_cog_files})

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """投票被刪除後 bot 重啟，留在 Discord 上的按鈕沒有 view 接，這裡回「此投票已不存在」。

        py-cord 先把 component interaction 交給已註冊的 view（並設定 interaction.view）才派送這個事件，
        所以 view 接得到的一律跳過，正常投票不會多查資料庫。
        """
        if (
            interaction.type != discord.InteractionType.component
            or interaction.view is not None
            or interaction.response.is_done()
        ):
            return
        poll_id = poll_id_of_button((interaction.data or {}).get("custom_id"))
        if poll_id is None or sclient.sqldb.get_poll_fresh(poll_id) is not None:
            return
        await reply_poll_gone(interaction)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        is_owner = await self.bot.is_owner(message.author)

        if not is_owner:
            # 被提及回報
            if self.bot.user in message.mentions:
                await self.bot.mentioned(message)
            # 被提及所有人回報
            if message.mention_everyone and not message.author.bot:
                await self.bot.mention_everyone(message)

        # 私人訊息回報
        if isinstance(message.channel, discord.DMChannel) and message.author != self.bot.user:
            await self.bot.dm(message)
            return

        # AI 對話；歸 AI 處理的訊息不出介紹 embed，但貢丸防制照跑
        try:
            handled_by_ai = await handle_message(self.bot, message)
        except Exception:
            log.exception("AI chat failed", extra={"message_id": message.id})
            handled_by_ai = True

        # 介紹
        if not handled_by_ai and message.content == self.bot.user.mention:
            await message.reply(embed=self.bot.about_embed())
            return

        if message.guild and message.guild.id == happycamp_guild[0] and not message.author.bot:
            # 貢丸防制
            if not is_owner:
                if (
                    message.author.get_role(1160460037114822758)
                    or message.author.get_role(1161644357410107483)
                    or message.author.get_role(1178151415403790478)
                ):
                    result = None
                elif message.author.get_role(1162721481520852993):
                    p = re.compile(
                        r"(?:貢(\S*|\s*)*丸|贡(\S*|\s*)*丸|Meat(\S*|\s*)*ball|貢(\S*|\s*)*ㄨ(\S*|\s*)*ㄢ)(?!殲滅黨)",
                        re.IGNORECASE,
                    )
                    result = p.search(message.content)
                else:
                    p = re.compile(r"(?:貢(\S*|\s*)*丸|贡(\S*|\s*)*丸|Meat(\S*|\s*)*ball)(?!殲滅黨)", re.IGNORECASE)
                    result = p.search(message.content)

                if result:
                    try:
                        reason = "打出貢丸相關詞彙"
                        # await message.delete(reason=reason)
                        last = timedelta(seconds=60)
                        await message.author.timeout_for(duration=last, reason=reason)

                        embed = BotEmbed.simple_warn_sheet(message.author, self.bot.user, last=last, reason=reason)
                        await message.channel.send(f"{message.author.mention} 貢丸很危險 不要打貢丸知道嗎", embed=embed)
                        dbuser = sclient.sqldb.get_dcuser(message.author.id)
                        if dbuser.meatball_times is None:
                            dbuser.meatball_times = 1
                        else:
                            dbuser.meatball_times += 1
                        sclient.sqldb.merge(dbuser)
                    except Exception:
                        log.exception()

                # 洗頻防制
                # spam_count = 0
                # try:
                #     now = datetime.now()
                #     async for past_message in message.channel.history(limit=6, oldest_first=True, after=now-timedelta(seconds=3)):
                #         if past_message.author == message.author:
                #             spam_count += 1

                #     if spam_count >= 5 and not message.author.timed_out:
                #         await message.author.timeout_for(duration=timedelta(seconds=60),reason="快速發送訊息")
                #         if message.channel.last_message.author != self.bot.user:
                #             await message.channel.purge(limit=10,check=lambda message, user_id=message.author.id: check_spam(message, user_id), around=now)
                #             await message.channel.send(f"{message.author.mention} 請不要快速發送訊息")
                # except (discord.errors.Forbidden, AttributeError):
                #     pass

            # 跨群聊天Ver.1.0
            # if not message.author.bot and message.channel.id in crass_chat_channels:
            #     await message.delete()

            #     embed=discord.Embed(description=message.content,color=0x4aa0b5)
            #     embed.set_author(name=message.author,icon_url=message.author.display_avatar.url)
            #     embed.set_footer(text=f'來自: {message.guild}')

            #     for i in crass_chat_channels:
            #         channel = self.bot.get_channel(i)
            #         if channel:
            #             await channel.send(embed=embed)
            #     return

    # @commands.Cog.listener("on_message")
    # async def ai_trigger(self, message: discord.Message):
    #     #ai chat
    #     if message.guild and message.content and message.guild.id in ai_access_guilds and (len(message.content) > 1 or message.attachments) and message.content.startswith(".") and not message.content.startswith(".", 1, 2):
    #         async with message.channel.typing():
    #             image_bytes = None
    #             file = None
    #             if message.attachments:
    #                 att = message.attachments[0]
    #                 if att.content_type.startswith("image"):
    #                     image_bytes = await att.read()
    #                 elif att.content_type == "application/pdf":
    #                     file = sclient.starai.get_or_set_file(att.filename, await att.read())

    #         text = sclient.starai.generate_response(f"{Jsondb.get_member_name(message.author.id) or message.author.name}：{message.content[1:]}", image_bytes, file)
    #         if text:
    #             await message.reply(text,mention_author=False)
    #         else:
    #             await message.add_reaction('❌')

    @commands.Cog.listener("on_message")
    async def keyword_trigger(self, message: discord.Message):
        # 關鍵字觸發
        if message.content.startswith("!") and message.author != self.bot.user:
            word = message.content.lstrip("!")
            if word == "azusa":
                bot_user = self.bot.get_user(1203368856647630878)
                assert bot_user
                embed = BotEmbed.user(
                    user=bot_user,
                    description="你好~我是假裝成星羽的Azusa，是一個discord機器人喔~\n你不可以輸入 </help:1067700245015834638> 來查看所有指令的用法\n\n希望我能在discord上幫助到你喔~\n有任何建議與需求不可以使用 </feedback:1067700244848058386> 指令\n\n支援伺服器：https://discord.gg/ye5yrZhYGF",
                )
                embed.set_footer(text="此機器人由 XX12 負責搞事")
                await message.reply(embed=embed)
            # elif word in keywords:
            #     await message.reply(keywords[word])

    # @commands.Cog.listener()
    # async def on_raw_reaction_add(self, payload):
    #     if payload.message_id == 640679249245634635:
    #         if str(payload.emoji) == '🍍':
    #             channel = self.bot.get_channel(706810474326655026)
    #             user = self.bot.get_user(payload.user_id)
    #             await channel.set_permissions(user,view_channel=True,reason='身分組選擇:加入')

    # @commands.Cog.listener()
    # async def on_raw_reaction_remove(self, payload):
    #     if payload.message_id == 640679249245634635:
    #         if str(payload.emoji) == '🍍':
    #             channel = self.bot.get_channel(706810474326655026)
    #             user = self.bot.get_user(payload.user_id)
    #             await channel.set_permissions(user,overwrite=None,reason='身分組選擇:退出')

    @commands.Cog.listener("on_voice_state_update")
    async def dynamic_room_trigger(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        # 動態語音
        if after.channel and (lobby_data := sclient.sqldb.cache.dynamic_voice_lobby.get(after.channel.id)):
            # 新增
            guild = after.channel.guild
            category = after.channel.category
            me = after.channel.guild.me
            # permission = discord.Permissions.advanced()
            # permission.manage_channels = True
            # overwrites = discord.PermissionOverwrite({user:permission})

            overwrites = {
                target: perms
                for target, perms in after.channel.overwrites.items()
                if (isinstance(target, discord.Member) and me.top_role > target.top_role)
                or (isinstance(target, discord.Role) and me.top_role > target)
            }
            if me.top_role > member.top_role:
                if member in overwrites:
                    # *注意成員位階比較高的情況
                    overwrites[member].manage_channels = True
                    overwrites[member].manage_roles = True
                    overwrites[member].view_channel = True
                else:
                    overwrites[member] = discord.PermissionOverwrite(
                        manage_channels=True, manage_roles=True, view_channel=True
                    )

            if me in overwrites:
                overwrites[me].manage_channels = True
                overwrites[me].manage_roles = True
                overwrites[me].view_channel = True
                overwrites[me].send_messages = True
            else:
                overwrites[me] = discord.PermissionOverwrite(
                    manage_channels=True, manage_roles=True, view_channel=True, send_messages=True
                )

            channel_name = (
                lobby_data.default_room_name.replace("{member}", member.name)
                if lobby_data.default_room_name is not None
                else f"{member.name}的頻道"
            )
            try:
                new_channel = await guild.create_voice_channel(
                    name=channel_name, reason="動態語音：新增", category=category, overwrites=overwrites
                )
            except discord.errors.Forbidden:
                try:
                    for overwrite in overwrites.values():
                        overwrite.manage_roles = None

                    new_channel = await guild.create_voice_channel(
                        name=channel_name, reason="動態語音：新增", category=category, overwrites=overwrites
                    )
                    log.debug(
                        "Created dynamic voice channel %s without manage_roles permission in %s",
                        new_channel.id,
                        guild.id,
                    )
                except discord.errors.Forbidden:
                    await after.channel.send(
                        f"{member.mention} 我無法創建動態語音頻道，請檢查我的權限", delete_after=10
                    )
                    log.debug("Failed to create dynamic voice channel from lobby %s in %s", after.channel.id, guild.id)
                    return
            sclient.sqldb.add_dynamic_voice(new_channel.id, member.id, guild.id)
            try:
                await member.move_to(new_channel)
            except discord.errors.HTTPException:
                await after.channel.send(f"{member.mention} 我無法把你移動至 {new_channel.mention}", delete_after=10)
                log.debug(
                    "Failed to move member %s to dynamic voice channel %s in %s", member.id, new_channel.id, guild.id
                )

            await asyncio.sleep(2)
            # 檢查使用者是否進入
            if self.bot.get_channel(new_channel.id) and len(new_channel.members) == 0:
                try:
                    await new_channel.delete(reason="動態語音：移除")
                    sclient.sqldb.remove_dynamic_voice(new_channel.id)
                except discord.errors.NotFound:
                    log.warning("動態語音頻道已不存在", extra={"channel_id": new_channel.id})
                except discord.errors.Forbidden:
                    log.warning("無法刪除動態語音頻道", extra={"channel_id": new_channel.id})
            return

        # 移除
        elif (
            before.channel and not before.channel.members and sclient.sqldb.getif_dynamic_voice_room(before.channel.id)
        ):
            try:
                await before.channel.delete(reason="動態語音：移除")
                sclient.sqldb.remove_dynamic_voice(before.channel.id)
            except discord.errors.Forbidden:
                await before.channel.send(f"{member.mention} 我無法刪除動態語音頻道", delete_after=5)
                return

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ):
        if debug_mode:
            return

        guildid = get_guildid(before, after)

        # 語音進出紀錄
        voice_log_data = sclient.sqldb.cache.voice_log.get(guildid)
        if voice_log_data is not None:
            NowTime = datetime.now()

            if before.channel:
                before_text = (
                    before.channel.mention
                    if not sclient.sqldb.getif_dynamic_voice_room(before.channel.id)
                    else before.channel.name + " (動態語音)"
                )
            else:
                before_text = ""
            if after.channel:
                after_text = (
                    after.channel.mention
                    if not sclient.sqldb.getif_dynamic_voice_room(after.channel.id)
                    else after.channel.name + " (動態語音)"
                )
            else:
                after_text = ""

            if not before.channel:
                embed = discord.Embed(description=f"{member.mention} 進入語音", color=0x4AA0B5, timestamp=NowTime)
                embed.add_field(name="頻道", value=f"{after_text}", inline=False)
            elif not after.channel:
                embed = discord.Embed(description=f"{member.mention} 離開語音", color=0x4AA0B5, timestamp=NowTime)
                embed.add_field(name="頻道", value=f"{before_text}", inline=False)
            elif before.channel != after.channel:
                embed = discord.Embed(description=f"{member.mention} 更換語音", color=0x4AA0B5, timestamp=NowTime)
                embed.add_field(name="頻道", value=f"{before_text}->{after_text}", inline=False)
            else:
                return

            username = member.name if member.discriminator == "0" else member
            embed.set_author(name=username, icon_url=member.display_avatar.url)
            embed.set_footer(text=member.guild.name)

            log_channel = self.bot.get_channel(voice_log_data[0])
            if log_channel is None:
                log.debug("voice log channel %s not found in guild %s", voice_log_data[0], member.guild.id)
                return
            await log_channel.send(embed=embed)

        # 舞台發言
        # if check_event_stage(before) or check_event_stage(after):
        #     kp_user = self.bot.get_guild(613747262291443742).get_member(713748326377455676)
        #     #調查員、特許證舞台發言
        #     if after.suppress and after.channel and ( user.get_role(1126820808761819197) or (user.get_role(1130849778264195104) and not kp_user in after.channel.members) ):
        #         await user.request_to_speak()
        #         await asyncio.sleep(0.5)

        #     if user == kp_user and before.channel != after.channel:
        #         if after.channel:
        #             for member in after.channel.members:
        #                 if not member.voice.suppress and not member.get_role(1126820808761819197):
        #                     await member.edit(suppress=True)
        #                     await asyncio.sleep(0.5)

        #         if before.channel:
        #             for member in before.channel.members:
        #                 if member.voice.suppress and member.get_role(1126820808761819197):
        #                     await member.request_to_speak()
        #                     await asyncio.sleep(0.5)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if debug_mode:
            return

        # 離開通知
        guildid = member.guild.id
        dbdata = sclient.sqldb.get_notify_channel(guildid, NotifyChannelType.MemberLeave)

        if dbdata:
            username = member.name if member.discriminator == "0" else f"{member.name}#{member.discriminator}"
            text = (
                dbdata.message.replace("{member}", member.mention).replace("{guild}", member.guild.name)
                if dbdata.message
                else f"{member.mention} ({username}) 離開了我們"
            )
            await self.bot.get_channel(dbdata.channel_id).send(text)

        # 離開日誌
        notify_data = sclient.sqldb.get_notify_channel(guildid, NotifyChannelType.LeaveLog)
        if notify_data:
            log_channel_id = notify_data.channel_id
            channel = self.bot.get_channel(log_channel_id)
            description = f"{member.mention} 離開了伺服器"
            roles_mention = [r.mention for r in member.roles if not r.is_default()]
            if roles_mention:
                description += f"\n身分組：{', '.join(roles_mention)}"
            if member.joined_at:
                description += f"\n加入時長：{timedelta(seconds=int((nowtz() - member.joined_at).total_seconds()))}"
            embed = BotEmbed.general(
                name=member.name, title="成員離開", description=description, icon_url=member.display_avatar.url
            )
            embed.timestamp = nowtz()
            embed.set_footer(text=f"ID: {member.id}")
            await channel.send(embed=embed)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if debug_mode:
            return

        # 加入通知
        guildid = member.guild.id
        dbdata = sclient.sqldb.get_notify_channel(guildid, NotifyChannelType.MemberJoin)

        if dbdata:
            username = member.name if member.discriminator == "0" else f"{member.name}#{member.discriminator}"
            text = (
                dbdata.message.replace("{member}", member.mention).replace("{guild}", member.guild.name)
                if dbdata.message
                else f"{member.mention} ({username}) 加入了我們"
            )

            channel = self.bot.get_channel(dbdata.channel_id)
            if channel:
                await channel.send(text)
            else:
                log.warning("Member join channel not found", extra={"channel_id": dbdata.channel_id})

        # 加入日誌 / 警告系統：管理員通知
        notify_data = sclient.sqldb.get_notify_channel(guildid, NotifyChannelType.JoinLog)
        if notify_data:
            log_channel_id = notify_data.channel_id
            dbdata = sclient.sqldb.get_warnings_count(member.id)
            description = (
                f"{member.mention} ({member.id})\n共有 {dbdata} 筆跨群紀錄"
                if dbdata
                else f"{member.mention} 加入了伺服器"
            )
            description += f"\n第 {member.guild.member_count} 位成員"

            channel = self.bot.get_channel(log_channel_id)
            embed = BotEmbed.general(
                name=member.name, title="成員加入", description=description, icon_url=member.display_avatar.url
            )
            embed.timestamp = nowtz()
            embed.set_footer(text=f"ID: {member.id}")
            if channel:
                await channel.send(embed=embed)
            else:
                log.warning("Member join log channel not found", extra={"channel_id": log_channel_id})

        # 快樂營戶籍註冊
        if guildid == happycamp_guild[0]:
            earlest_guildid = check_registration(member)
            if earlest_guildid and earlest_guildid != happycamp_guild[0]:
                from starlib.database.postgresql.models import DiscordUser

                dbdata = sclient.sqldb.get_registration_by_guildid(earlest_guildid)
                user = DiscordUser(discord_id=member.id, registrations_id=dbdata.registrations_id)
                sclient.sqldb.merge(user)
                await member.add_roles(member.guild.get_role(dbdata.role_id), reason="加入的最早伺服器")

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        if _tracks_membership(self.bot):
            guild_membership.record(guild, "join")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        if _tracks_membership(self.bot):
            guild_membership.record(guild, "leave")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        guildid = after.guild.id
        member = after
        if guildid in happycamp_guild and before.nick != after.nick:
            p2 = re.compile(r"冠宇")
            nick = after.nick

            if nick and p2.search(nick):
                role2 = after.guild.get_role(1145762872685764639)
                await member.add_roles(role2)
            else:
                role2 = member.get_role(1145762872685764639)
                if role2:
                    await member.remove_roles(role2)

    # @commands.Cog.listener()
    # async def on_presence_update(self,before:discord.Member, after:discord.Member):
    #     if not after.bot and after.guild.id in main_guilds  and after.activities and after.voice:
    #         if get_playing_ow2(after):
    #             list = []
    #             channel = self.bot.get_channel(703617778095095958)
    #             for member in after.voice.channel.members:
    #                 if get_playing_ow2(member):
    #                     list.append(member)

    #             if len(list) >= 2 or (len(channel.members) >= 2 and list):
    #                 for member in list:
    #                     await member.move_to(channel)
    #                     await asyncio.sleep(0.5)

    @commands.Cog.listener()
    async def on_audit_log_entry(self, entry: discord.AuditLogEntry):
        if (
            entry.guild.id == happycamp_guild[0]
            and entry.action == discord.AuditLogAction.member_update
            and entry.user != self.bot.user
        ):
            member: discord.Member = entry.target
            if member.timed_out and entry.user != member:
                await asyncio.sleep(10)
                await member.remove_timeout()


def setup(bot):
    bot.add_cog(event(bot))
