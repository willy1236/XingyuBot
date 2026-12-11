from __future__ import annotations

import asyncio
import io
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import discord
import matplotlib
import numpy as np
from apscheduler.jobstores.base import JobLookupError
from apscheduler.triggers.date import DateTrigger
from discord.utils import format_dt
from sqlalchemy.orm.exc import StaleDataError

from starDiscord.uiElement.base_view import BaseView
from starlib import BotEmbed, Jsondb, sqldb
from starlib.database import (
    Giveaway,
    GiveawayUser,
    HappycampApplicationForm,
    HappycampVIP,
    McsmInstanceStatus,
    McsmServerAction,
    Poll,
    PollRole,
)
from starlib.exceptions import FeatureNotConfiguredError
from starlib.instance import mcsm_api, vip_admin_channel
from starlib.polls import PollResults
from starlib.tickets import DEFAULT_BUTTON_LABEL
from starlib.utils import find_netbird_network, find_radmin_vpn_network, nowtz

log = logging.getLogger(__name__)
GIVEAWAY_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)

if TYPE_CHECKING:
    from starlib.database import SQLRepository
    from starlib.database.postgresql.models import PollOption, ReactionRoleOption, TRPGStoryOption, TRPGStoryPlot
    from starlib.providers.general.models import McsmInstance, McsmServerSummary

    from ..bot import DiscordBot
    from ..ticket_channel import TicketActionError
    from ..ticket_lobby import TicketOpenError


class DeletePetView(BaseView):
    def __init__(self):
        super().__init__(timeout=30)

    @discord.ui.button(label="放生寵物", style=discord.ButtonStyle.danger)
    async def button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        user = interaction.user
        sqldb.remove_user_pet(user.id)
        button.disabled = True
        await interaction.response.edit_message(content="寵物已放生", view=self)


class DeleteAddRoleView(BaseView):
    def __init__(self, role: discord.Role, creater: discord.Member):
        super().__init__(timeout=30)
        self.role = role
        self.creater = creater

    async def on_timeout(self):
        try:
            self.clear_items()
            sqldb.add_role_save(self.role)
            log.info("Role saved", extra={"role": str(self.role)})
            await self.message.edit(view=self)
        except discord.errors.NotFound:
            pass

    @discord.ui.button(label="刪除身分組", style=discord.ButtonStyle.danger)
    async def button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        if interaction.user == self.creater:
            role = self.role
            await role.delete()
            self.clear_items()
            await interaction.message.delete()
        else:
            await interaction.response.send_message(content="只有使用此指令的用戶可以刪除", ephemeral=True)


POLL_GONE_TEXT = "此投票已不存在"


async def reply_poll_gone(interaction: discord.Interaction) -> None:
    """投票已被刪除時的回應：ephemeral 告知，並嘗試移除訊息上的按鈕（失敗忽略）。

    view callback 與 bot_event 的 on_interaction 都可能回應同一個 interaction，先到者回，後到者的錯誤忽略。
    """
    try:
        await interaction.response.send_message(POLL_GONE_TEXT, ephemeral=True)
    except discord.InteractionResponded, discord.HTTPException:
        pass
    if interaction.message is not None:
        try:
            await interaction.message.edit(view=None)
        except discord.HTTPException:
            pass


async def poll_is_gone(interaction: discord.Interaction, view: PollView) -> bool:
    """投票按鈕 callback 的開頭檢查：投票已不存在時回覆並回傳 True（同時把 view.poll 更新為最新資料）。"""
    if view.reload():
        return False
    await reply_poll_gone(interaction)
    return True


class PollOptionButton(discord.ui.Button):
    def __init__(self, option: PollOption, custom_id: str, row: int = None):
        super().__init__(label=option.option_name, custom_id=custom_id, row=row)
        self.option = option

    async def callback(self, interaction):
        view: PollView = self.view
        if await poll_is_gone(interaction, view):
            return
        can_vote = False
        have_only_role = False
        vote_magnification = 1
        if view.role_dict:
            for roleid in view.role_dict:
                if view.role_dict[roleid][0]:
                    have_only_role = True
                    role = interaction.user.get_role(roleid)
                    if role:
                        can_vote = True

                if view.role_dict[roleid][1] > vote_magnification:
                    vote_magnification = view.role_dict[roleid][1]

        if not view.role_dict or (have_only_role and can_vote):
            r = view.sqldb.set_user_poll(
                self.option.poll_id,
                interaction.user.id,
                self.option.option_id,
                nowtz(),
                vote_magnification,
                view.poll.number_of_user_votes,
            )
            if r == 2:
                await interaction.response.send_message(
                    f"{interaction.user.mention} 已投了 {view.poll.number_of_user_votes} 票而無法投票", ephemeral=True
                )
            elif r == 1:
                await interaction.response.send_message(
                    f"{interaction.user.mention} 已投票給 {self.label} {vote_magnification} 票", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    f"{interaction.user.mention} 已取消投票給 {self.label}", ephemeral=True
                )
        else:
            await interaction.response.send_message(f"{interaction.user.mention}：你沒有投票資格", ephemeral=True)


class PollEndButton(discord.ui.Button):
    def __init__(self, poll_id):
        super().__init__(label="結算投票", custom_id=f"end_poll_{poll_id}", style=discord.ButtonStyle.danger)

    async def callback(self, interaction):
        view: PollView = self.view
        if await poll_is_gone(interaction, view):
            return
        if interaction.user.id == view.poll.creator_id or (view.bot and await view.bot.is_owner(interaction.user)):
            # 先 defer：若鎖被其他結算佔住，避免超過 Discord 的 3 秒回應期限
            await interaction.response.defer()
            # 用按鈕的 interaction 更新訊息，舊投票與缺少讀取訊息歷史權限時也更新得了
            outcome = await view.finish(edit=interaction.edit_original_response)
            if outcome.status == "already_ended":
                await interaction.followup.send("此投票已結算", ephemeral=True)
            elif outcome.status == "not_found":
                await interaction.followup.send("此投票已不存在", ephemeral=True)
            elif outcome.message_failure:
                await interaction.followup.send(f"投票已結算，但{outcome.message_failure_text}", ephemeral=True)
        else:
            await interaction.response.send_message("錯誤：只有投票發起人才能結算", ephemeral=True)


class PollResultButton(discord.ui.Button):
    def __init__(self, poll_id):
        super().__init__(label="查看結果", custom_id=f"poll_result_{poll_id}", style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        view: PollView = self.view
        if await poll_is_gone(interaction, view):
            return
        if not view.poll.results_only_initiator or interaction.user.id == view.poll.creator_id:
            embed = view.results_embed(interaction.guild)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        else:
            await interaction.response.send_message("錯誤：此投票只有發起人才能查看結果", ephemeral=True)


class PollCanenlButton(discord.ui.Button):
    def __init__(self, poll_id):
        super().__init__(label="取消投票", custom_id=f"vote_canenl_{poll_id}", style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        view: PollView = self.view
        if await poll_is_gone(interaction, view):
            return
        view.sqldb.remove_user_poll(view.poll.poll_id, interaction.user.id)
        await interaction.response.send_message(f"{interaction.user.mention} 已取消投票", ephemeral=True)


class PollNowButton(discord.ui.Button):
    def __init__(self, poll_id):
        super().__init__(label="目前選擇", custom_id=f"vote_now_{poll_id}", style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        view: PollView = self.view
        if await poll_is_gone(interaction, view):
            return
        dbdata = view.sqldb.get_user_poll(view.poll.poll_id, interaction.user.id)
        if dbdata:
            vote_mag = dbdata[0][0].vote_magnification
            options_name = ",".join([data[1] for data in dbdata])
            await interaction.response.send_message(
                f"{interaction.user.mention} 投給 {options_name} {vote_mag}票", ephemeral=True
            )
        else:
            await interaction.response.send_message(f"{interaction.user.mention} 沒有投給任何選項", ephemeral=True)


_poll_locks: dict[int, asyncio.Lock] = {}


def poll_lock(poll_id: int) -> asyncio.Lock:
    """每個投票一把鎖：結算（含訊息更新）在 bot 的事件迴圈上序列化，同一個投票只結算一次。"""
    return _poll_locks.setdefault(poll_id, asyncio.Lock())


#: 結算時訊息沒能更新的原因（message_failure 的值）
MESSAGE_FAILURE_TEXT = {
    "message_unknown": "投票建立於功能更新前，找不到投票訊息",
    "channel_missing": "投票所在頻道已不存在",
    "message_missing": "投票訊息已被刪除",
    "no_permission": "星羽在頻道缺少權限，無法讀取或編輯投票訊息",
    "failed": "更新投票訊息時發生錯誤",
}


@dataclass
class PollOutcome:
    """PollView.finish 的結果。

    status: ok 已結算；already_ended 呼叫時投票已經結算（視為成功）；not_found 投票不存在。
    message_failure: 已結算但訊息沒能更新時的原因代碼（MESSAGE_FAILURE_TEXT 的 key），更新成功為 None。
    """

    status: str
    message_failure: str | None = None

    @property
    def message_failure_text(self) -> str | None:
        return MESSAGE_FAILURE_TEXT.get(self.message_failure) if self.message_failure else None


class PollSendError(Exception):
    """建立投票時訊息沒能送出；code 為 channel_missing、no_permission、failed"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class PollView(BaseView):
    if TYPE_CHECKING:
        poll: Poll
        sqldb: SQLRepository
        bot: discord.Bot

    def __init__(self, poll: Poll, sqldb, bot):
        super().__init__(timeout=None)
        self.poll = poll
        self.sqldb = sqldb
        self.bot = bot
        self._role_dict = {}
        # TODO: change_vote (decide if user can change his/her vote or not)

        self.add_item(PollEndButton(poll.poll_id))
        if poll.check_results_in_advance:
            self.add_item(PollResultButton(poll.poll_id))
        self.add_item(PollCanenlButton(poll.poll_id))
        self.add_item(PollNowButton(poll.poll_id))

        dbdata = self.sqldb.get_poll_options(poll.poll_id)
        i = 5
        for option in dbdata:
            custom_id = f"poll_{poll.poll_id}_{option.option_id}"
            self.add_item(PollOptionButton(option=option, custom_id=custom_id, row=int(i / 5)))
            i += 1

    @classmethod
    async def create_and_send(
        cls,
        send: Callable[[discord.Embed, PollView], Awaitable[discord.Message]],
        channel_id: int,
        *,
        bot: DiscordBot,
        creator_id: int,
        guild_id: int,
        title: str,
        options: list[str],
        show_name: bool,
        check_results_in_advance: bool,
        results_only_initiator: bool,
        number_of_user_votes: int,
        ban_alternate_account_voting: bool,
        only_roles: list[int],
        role_weights: dict[int, int],
        deadline: datetime | None = None,
    ) -> Poll:
        """寫入投票、呼叫 send(embed, view) 發出訊息，再存訊息 ID 與 channel_id。

        send 由呼叫端決定（指令沿用 interaction 回應，後台用 channel.send），必須回傳送出的訊息。
        欄位驗證不在這裡，呼叫端先跑 `starlib.polls.validate_poll_input`。
        發送失敗時刪掉剛寫的資料並丟出 PollSendError。
        """
        poll = Poll(
            title=title,
            creator_id=creator_id,
            created_at=nowtz(),
            message_id=None,
            channel_id=channel_id,
            guild_id=guild_id,
            ban_alternate_account_voting=ban_alternate_account_voting,
            show_name=show_name,
            check_results_in_advance=check_results_in_advance,
            results_only_initiator=results_only_initiator,
            number_of_user_votes=number_of_user_votes,
            can_change_vote=None,  # implemented in the future
            deadline=deadline,
        )
        sqldb.add(poll)
        message = None
        try:
            sqldb.add_poll_option(poll.poll_id, options)
            for role_id in set(only_roles) | set(role_weights):
                sqldb.merge(
                    PollRole(
                        poll_id=poll.poll_id,
                        role_id=role_id,
                        is_only_role=role_id in only_roles,
                        role_magnification=role_weights.get(role_id, 1),
                    )
                )

            view = cls(poll, sqldb, bot)
            message = await send(view.embed(bot.get_guild(guild_id)), view)
            poll.message_id = message.id
            sqldb.merge(poll)
            if poll.deadline is not None:
                view.schedule_end()
        except Exception as e:
            if message is not None:
                # 訊息已發出才失敗：刪掉訊息，不在頻道留下沒有資料的投票
                try:
                    await message.delete()
                except discord.HTTPException:
                    log.warning(
                        "poll create: delete orphan message failed", extra={"poll_id": poll.poll_id}, exc_info=True
                    )
            sqldb.delete_poll(poll.poll_id)
            if isinstance(e, discord.NotFound):
                raise PollSendError("channel_missing") from e
            if isinstance(e, discord.Forbidden):
                raise PollSendError("no_permission") from e
            if isinstance(e, discord.HTTPException):
                log.warning(
                    "poll create: send failed", extra={"guild_id": guild_id, "channel_id": channel_id}, exc_info=True
                )
                raise PollSendError("failed") from e
            raise
        return poll

    @property
    def _job_id(self) -> str:
        return f"poll_end_{self.poll.poll_id}"

    def schedule_end(self):
        """排程在 deadline 自動結算，已過期則 10 秒後結算。排程只存在記憶體，bot 啟動時要重排"""
        if self.poll.deadline is None:
            return
        run_at = max(self.poll.deadline, nowtz() + timedelta(seconds=10))
        # misfire_grace_time=None：event loop 被阻塞（如繪製圓餅圖）而晚執行時照樣執行，預設 1 秒會讓 job 被跳過、投票停在進行中；finish 在鎖內重讀，晚執行沒有副作用
        self.bot.scheduler.add_job(
            self.auto_end, DateTrigger(run_at), id=self._job_id, replace_existing=True, misfire_grace_time=None
        )

    async def auto_end(self):
        """排程到期的結算；沒有人看回傳值，結算沒完成要留紀錄"""
        try:
            outcome = await self.finish()
        except Exception:
            log.exception("poll auto end failed", extra={"poll_id": self.poll.poll_id})
            return
        if outcome.status not in ("ok", "already_ended") or outcome.message_failure:
            log.error(
                "poll auto end did not publish",
                extra={
                    "poll_id": self.poll.poll_id,
                    "status": outcome.status,
                    "message_failure": outcome.message_failure,
                },
            )

    def reload(self) -> bool:
        """從資料庫重讀投票。長駐的 view 與排程 job 持有的 instance 可能已過期，結算前一定要重讀。"""
        fresh = self.sqldb.get_poll_fresh(self.poll.poll_id)
        if fresh is None:
            return False
        self.poll = fresh
        return True

    @staticmethod
    def missing_permissions(channel: discord.abc.Messageable, perms: discord.Permissions) -> list[str]:
        """結算時 bot 要讀取並編輯投票訊息；回傳 perms 在 channel 缺少的權限名稱（中文），齊全時為空 list"""
        send = (
            ("send_messages_in_threads", "在討論串發送訊息")
            if isinstance(channel, discord.Thread)
            else ("send_messages", "發送訊息")
        )
        required = [("view_channel", "檢視頻道"), ("read_message_history", "讀取訊息歷史"), send]
        return [label for attr, label in required if not getattr(perms, attr)]

    async def finish(self, edit: Callable[..., Awaitable] | None = None) -> PollOutcome:
        """結算投票並更新訊息（按鈕、指令、後台與排程共用）。投票已結算時不會再結算一次，必須在 bot loop 上執行。

        edit: 呼叫端提供的更新訊息方式（按鈕傳 interaction.edit_original_response），有的話不用 fetch 訊息。
        """
        async with poll_lock(self.poll.poll_id):
            if not self.reload():
                return PollOutcome("not_found")
            if self.poll.end_at is not None:
                return PollOutcome("already_ended")
            self.poll.end_at = nowtz()
            self.poll = self.sqldb.merge(self.poll)
            try:
                failure = await self.publish(edit)
            except Exception:
                # end_at 已寫入：非預期錯誤也要記成 message_failure，不能讓投票停在「已結算但訊息沒變、也沒有失敗原因」
                log.exception("poll publish: unexpected error", extra={"poll_id": self.poll.poll_id})
                failure = "failed"
            if failure != self.poll.message_failure:
                self.poll.message_failure = failure
                try:
                    self.poll = self.sqldb.merge(self.poll)
                except StaleDataError:
                    # 更新訊息期間投票被後台刪掉（刪除不取 poll_lock）：資料已不在，與一開始就不存在同樣處理
                    return PollOutcome("not_found")
            if self.poll.deadline is not None:
                # 截止前手動結算：移除排程，到期時就不會再來一次；自動結算觸發的那次 job 已不在
                try:
                    self.bot.scheduler.remove_job(self._job_id)
                except JobLookupError:
                    pass
            return PollOutcome("ok", failure)

    async def publish(self, edit: Callable[..., Awaitable] | None = None) -> str | None:
        """把結果更新到投票訊息（清掉按鈕、換成結果與圓餅圖）；回傳沒能更新的原因代碼，成功為 None。"""
        guild = self.bot.get_guild(self.poll.guild_id)
        embed, image_buffer = self.results_embed(guild, True)  # type: ignore
        self.clear_items()

        files = [discord.File(image_buffer, filename="pie.png")] if image_buffer else []

        async def _edit(edit_message: Callable[..., Awaitable]) -> str | None:
            try:
                await edit_message(embed=embed, view=self, files=files)
            except discord.NotFound:
                return "message_missing"
            except discord.Forbidden:
                return "no_permission"
            except discord.HTTPException:
                log.warning("poll publish: edit message failed", extra={"poll_id": self.poll.poll_id}, exc_info=True)
                return "failed"
            return None

        if edit is not None:
            return await _edit(edit)

        channel_id, message_id = self.poll.channel_id, self.poll.message_id
        if channel_id is None or message_id is None:
            return "message_unknown"
        try:
            channel = (guild.get_channel_or_thread(channel_id) if guild else None) or await self.bot.fetch_channel(
                channel_id
            )
        except discord.NotFound:
            return "channel_missing"
        except discord.Forbidden:
            return "no_permission"
        except discord.HTTPException:
            log.warning("poll publish: fetch channel failed", extra={"poll_id": self.poll.poll_id}, exc_info=True)
            return "failed"
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            return "message_missing"
        except discord.Forbidden:
            return "no_permission"
        except discord.HTTPException:
            log.warning("poll publish: fetch message failed", extra={"poll_id": self.poll.poll_id}, exc_info=True)
            return "failed"
        return await _edit(message.edit)

    @property
    def role_dict(self) -> dict[int, tuple[bool, int]]:
        if not self._role_dict:
            dbdata = self.sqldb.get_poll_role(self.poll.poll_id)
            self._role_dict = {}
            if dbdata:
                for data in dbdata:
                    role_id = data.role_id
                    is_only_role = data.is_only_role
                    role_magnification = data.role_magnification
                    self._role_dict[role_id] = (is_only_role, role_magnification)
        return self._role_dict

    def embed(self, guild: discord.Guild):
        """guild: 提供投票所在的伺服器"""
        only_role_list = []
        role_magification_list = []
        for roleid in self.role_dict:
            role = guild.get_role(roleid)
            if self.role_dict[roleid][0] is True:
                only_role_list.append(role.mention if role else str(roleid))
            if self.role_dict[roleid][1] > 1:
                mag = self.role_dict[roleid][1]
                role_magification_list.append(f"{role.mention}({mag})" if role else f"{roleid}({mag})")

        description = ""
        description += "- 使用投票實名制" if self.poll.show_name else "- 匿名投票"
        description += (
            ("\n- 僅限發起人能預先查看結果" if self.poll.results_only_initiator else "\n- 所有人都能預先查看結果")
            if self.poll.check_results_in_advance
            else "\n- 結果將在結束時公佈"
        )
        description += f"\n- 可選擇 {self.poll.number_of_user_votes} 個選項"
        if not self.poll.can_change_vote:
            description += "\n- 不允許變更投票"
        if self.poll.ban_alternate_account_voting:
            description += "\n- 小帳不算有效票"
        if self.poll.deadline is not None:
            description += f"\n- 截止時間：{format_dt(self.poll.deadline, 'f')}（{format_dt(self.poll.deadline, 'R')}）"

        if only_role_list:
            description += "\n- 可投票身分組：" + ",".join(only_role_list)
        if role_magification_list:
            description += "\n- 身分組投票權重：" + ",".join(role_magification_list)
        embed = BotEmbed.general(name="投票系統", title=self.poll.title, description=description)
        embed.set_footer(text=f"投票ID：{self.poll.poll_id}")

        author = guild.get_member(self.poll.creator_id)
        if author:
            embed.set_author(name=author.name, icon_url=author.display_avatar.url)
        return embed

    def results_embed(
        self, guild: discord.Guild | None, with_chart=False, show_name: bool | None = None
    ) -> tuple[discord.Embed, io.BytesIO | None] | discord.Embed:
        """產生結果 embed（各選項票數，實名投票另列投票人與權重）。

        guild: 用來查成員，查不到的成員以 <@id> 顯示
        with_chart: True 時一併回傳圓餅圖（只含票數大於 0 的選項）；沒有人投票時圖為 None
        show_name: 覆寫是否顯示投票人，None 時依投票設定
        """
        results = PollResults.load(self.sqldb, self.poll)
        if show_name is None:
            show_name = bool(self.poll.show_name)

        voters: dict[int, list[str]] = {}
        if show_name:
            for vote in results.votes:
                member = guild.get_member(vote.user_id) if guild else None
                name = member.mention if member else f"<@{vote.user_id}>"
                if vote.weight != 1:
                    name += f"({vote.weight})"
                voters.setdefault(vote.option_id, []).append(name)

        text = ""
        labels = []
        sizes = []
        for option in results.options:
            text += f"{option.name}： {option.count}票\n"
            if show_name:
                text += ",".join(voters.get(option.option_id, [])) + "\n"
            if option.count > 0:
                labels.append(option.name)
                sizes.append(option.count)

        embed = BotEmbed.simple(self.poll.title, description=text)
        embed.set_footer(text=f"投票ID：{self.poll.poll_id}")

        if with_chart:
            return embed, self.generate_chart(labels, sizes)
        return embed

    def generate_chart(self, labels, sizes) -> io.BytesIO | None:
        """畫圓餅圖；沒有任何票時回傳 None（matplotlib 對全為 0 的資料會丟 ValueError）"""
        if not sum(sizes):
            return None
        import matplotlib.pyplot as plt

        # 字形：依序選用主機上有的中文字型，Linux 主機沒有微軟正黑體時改用 Noto 等字型
        matplotlib.rcParams["font.family"] = "sans-serif"
        matplotlib.rcParams["font.sans-serif"] = [
            "Microsoft JhengHei",
            "Noto Sans CJK TC",
            "Noto Sans TC",
            "PingFang TC",
            "WenQuanYi Zen Hei",
            "DejaVu Sans",
        ]

        fig, ax = plt.subplots()

        # 圖表製作
        def data_string(s, d) -> str:
            t = int(round(s / 100.0 * float(sum(d))))  # 透過百分比反推原本的數值
            return f"{t}\n（{s:.1f}%）"

        # 設置顏色
        colors = ["gold", "yellowgreen", "lightcoral", "lightskyblue"]

        # 設置圓餅圖的突出顯示
        # explode = (0.1, 0, 0, 0)  # 將第一塊突出顯示

        # 繪製圓餅圖
        ax.pie(
            sizes, labels=labels, colors=colors, autopct=lambda i: data_string(i, sizes), shadow=False, startangle=140
        )
        # plt.pie()

        # 添加標題
        ax.set_title(self.poll.title)
        # plt.title()

        image_buffer = io.BytesIO()
        try:
            fig.savefig(image_buffer, format="png", dpi=200, bbox_inches="tight")
        finally:
            plt.close(fig)
        image_buffer.seek(0)

        return image_buffer


class ReactionRoleButton(discord.ui.Button):
    def __init__(self, dbdata: ReactionRoleOption):
        super().__init__(
            label=dbdata.title,
            style=dbdata.style if dbdata.style else discord.ButtonStyle.primary,
            emoji=dbdata.emoji,
            custom_id=f"ReactionRole_{dbdata.message_id}_{dbdata.role_id}",
        )
        self.role_id = dbdata.role_id

    async def callback(self, interaction):
        role = interaction.guild.get_role(self.role_id)
        if not role:
            await interaction.response.send_message("錯誤：身分組不存在，請聯絡管理員", ephemeral=True)
            return

        if interaction.user.get_role(self.role_id):
            await interaction.user.remove_roles(role)
            await interaction.response.send_message(f"已移除 {role.name} 身分組！", ephemeral=True)
        else:
            await interaction.user.add_roles(role)
            await interaction.response.send_message(f"已給予 {role.name} 身分組！", ephemeral=True)


class ReactionRoleView(BaseView):
    def __init__(self, message_id, roles: list[ReactionRoleOption]):
        super().__init__(timeout=None)
        self.message_id = message_id

        for r in roles:
            self.add_item(ReactionRoleButton(r))

    async def on_error(self, error: Exception, item: discord.ui.Item, interaction: discord.Interaction):
        if isinstance(error, FeatureNotConfiguredError):
            await super().on_error(error, item, interaction)
        elif isinstance(error, discord.Forbidden):
            await interaction.response.send_message(
                "錯誤：我沒有權限給予或移除身分組，可能為我的身分組位階較低或缺少必要權限", ephemeral=True
            )
        else:
            await interaction.response.send_message(f"發生錯誤：{error}", ephemeral=True)
            log.error("ReactionRoleView error", extra={"item": str(item)}, exc_info=error)


class TRPGPlotButton(discord.ui.Button):
    def __init__(self, option: TRPGStoryOption):
        super().__init__(
            label=option.option_title,
            style=discord.ButtonStyle.primary,
            custom_id=f"plot_{option.plot.id}_{option.option_id}",
        )
        self.option = option

    async def callback(self, interaction):
        view: TRPGPlotView = self.view
        if self.option.check_ability:
            ability = view.sqldb.get_trpg_cheracter_ability(interaction.user.id, self.option.check_ability)
            rd = random.randint(1, 100)

            text_list = [
                f"{ability.character.character_name if ability.character else interaction.user.mention} 已選擇 {self.label}\n"
                f"進行 {ability.ability.ability_name} 檢定：{rd} <= {ability.value}",
            ]
            if rd <= ability.value:
                text_list.append("，成功！")
            else:
                text_list.append("，失敗！")
                if self.option.check_ability == 1:
                    # 掉san
                    dice_n, dice = self.option.san_check_fall_dice.split("d")
                    san_reduce = 0
                    for _ in range(int(dice_n)):
                        san_reduce += random.randint(1, int(dice))

                    ability.value -= san_reduce
                    text_list.append(
                        f"\n{self.option.san_check_fall_dice}：{san_reduce}\nSAN值-{san_reduce}，剩餘{ability.value}"
                    )
                    view.sqldb.merge(ability)
                    if ability.value < ability.san_lower_limit:
                        text_list.append(f"\nSAN值低於{ability.san_lower_limit}，進入瘋狂狀態")
                        await view.next_plot(random.choice([1, 2]))

            text = "".join(text_list)
            await interaction.response.send_message(f"{text}", ephemeral=False)
            if ability.value >= ability.san_lower_limit:
                await view.next_plot(self.option.success_plot if rd <= ability.value else self.option.fail_plot)

        else:
            cheracter = view.sqldb.get_trpg_cheracter(interaction.user.id)
            await interaction.response.send_message(
                f"{cheracter.character_name if cheracter else interaction.user.mention} 已選擇 {self.label}",
                ephemeral=False,
            )
            await view.next_plot(self.option.lead_to_plot)


class TRPGPlotView(BaseView):
    def __init__(self, plot: TRPGStoryPlot, sqldb: SQLRepository):
        super().__init__(timeout=None)
        self.plot = plot
        self.sqldb = sqldb
        for option in plot.options:
            self.add_item(TRPGPlotButton(option))

    def embed(self):
        embed = BotEmbed.general(
            "TRPG故事線", Jsondb.get_picture("dice_001"), title=self.plot.title, description=self.plot.content
        )
        return embed

    async def next_plot(self, plot_id):
        self.disable_all_items()
        await self.message.edit(view=self)
        next = self.sqldb.get_trpg_plot(plot_id)
        view = TRPGPlotView(next, self.sqldb)
        await self.message.channel.send(embed=view.embed(), view=view)
        self.stop()


_giveaway_locks: dict[int, asyncio.Lock] = {}


def giveaway_lock(giveaway_id: int) -> asyncio.Lock:
    """每個抽獎一把鎖：開獎與重抽（含訊息與公告）在 bot 的事件迴圈上序列化，同一個抽獎不會同時處理兩次。"""
    return _giveaway_locks.setdefault(giveaway_id, asyncio.Lock())


#: 公告沒有送出的原因
ANNOUNCE_FAILURE_TEXT = {
    "channel_missing": "原頻道已不存在，沒有發出公告",
    "no_permission": "bot 在原頻道沒有發言權限，沒有發出公告",
    "failed": "公告送出失敗",
}


@dataclass
class GiveawayOutcome:
    """GiveawayView.finish／redraw 的結果。

    status: ok 已處理；already_ended 開獎時抽獎已經結束（視為成功）；not_found、not_ended（重抽時抽獎還沒結束）、
    not_participant、not_winner（指定的重抽對象不是參加者／中獎者）。
    announce_failure: 抽獎已處理但沒有公告時的原因代碼（ANNOUNCE_FAILURE_TEXT 的 key），公告成功為 None。
    no_replacement: 重抽時沒抽出新中獎者（沒有可替補的參加者）。
    """

    status: str
    announce_failure: str | None = None
    no_replacement: bool = False

    @property
    def announce_failure_text(self) -> str | None:
        return ANNOUNCE_FAILURE_TEXT.get(self.announce_failure) if self.announce_failure else None


class GiveawayJoinButton(discord.ui.Button):
    def __init__(self, giveaway: Giveaway):
        super().__init__(label="參加抽獎", style=discord.ButtonStyle.primary, custom_id=f"giveaway_join_{giveaway.id}")

    async def callback(self, interaction: discord.Interaction):
        view: GiveawayView = self.view
        view.reload()
        if not view.giveaway.is_on:
            await interaction.response.send_message("此抽獎已結束", ephemeral=True)
            return

        giveaway_user = view.sqldb.get_user_in_giveaway(view.giveaway.id, interaction.user.id)
        if giveaway_user:
            view.sqldb.delete(giveaway_user)
            await interaction.response.send_message(f"{interaction.user.mention} 離開了抽獎", ephemeral=True)
        else:
            giveaway_user = GiveawayUser(
                giveaway_id=view.giveaway.id, user_id=interaction.user.id, user_weight=1, join_at=nowtz()
            )
            view.sqldb.add(giveaway_user)
            await interaction.response.send_message(f"{interaction.user.mention} 參加了抽獎！", ephemeral=True)


class GiveawayEndButton(discord.ui.Button):
    def __init__(self, giveaway: Giveaway):
        super().__init__(label="結束抽獎", style=discord.ButtonStyle.danger, custom_id=f"giveaway_end_{giveaway.id}")

    async def callback(self, interaction: discord.Interaction):
        view: GiveawayView = self.view
        if interaction.user.id != view.giveaway.creator_id and not await view.bot.is_owner(interaction.user):
            await interaction.response.send_message("只有發起人才能結束抽獎！", ephemeral=True)
            return

        # 先 defer：若鎖被其他開獎／公告佔住，避免超過 Discord 的 3 秒回應期限
        await interaction.response.defer()
        async with giveaway_lock(view.giveaway.id):
            view.reload()
            embed = view.end_giveaway()
        if embed is None:
            await interaction.followup.send("此抽獎已結束", ephemeral=True)
            return
        await interaction.edit_original_response(embed=embed, view=view)
        await view.announce(interaction.message)


def _format_dt_seconds(dt: datetime) -> str:
    """Discord 時間戳顯示到秒（日期 + 含秒時間）"""
    return f"{format_dt(dt, 'd')} {format_dt(dt, 'T')}"


class GiveawayView(BaseView):
    """抽獎訊息的按鈕與開獎邏輯

    開獎只會發生一次：end_giveaway() 以 giveaway.is_on 判斷，按鈕結束與排程到期誰先觸發都只開獎一次。
    """

    MAX_DURATION = Giveaway.MAX_DURATION

    def __init__(self, giveaway: Giveaway, sqldb: SQLRepository, bot: DiscordBot):
        super().__init__(timeout=None)
        self.giveaway = giveaway
        self.sqldb = sqldb
        self.bot = bot
        self.new_winners_id: list[int] = []
        """最近一次開獎或重抽新抽出的中獎者"""
        if giveaway.is_on:
            self.add_item(GiveawayJoinButton(giveaway))
            self.add_item(GiveawayEndButton(giveaway))

    @property
    def deadline(self) -> datetime:
        """實際開獎時間，算法在 Giveaway.deadline"""
        return self.giveaway.deadline

    @property
    def _job_id(self) -> str:
        return f"giveaway_end_{self.giveaway.id}"

    def schedule_end(self):
        """排程在 deadline 自動開獎，已過期則 10 秒後開獎"""
        run_at = max(self.deadline, nowtz() + timedelta(seconds=10))
        self.bot.scheduler.add_job(self.auto_end, DateTrigger(run_at), id=self._job_id, replace_existing=True)

    def reload(self) -> bool:
        """從資料庫重讀抽獎。長駐的 view 與排程 job 持有的 instance 可能已過期，開獎或重抽前一定要重讀。"""
        fresh = self.sqldb.get_giveaway_fresh(self.giveaway.id)
        if fresh is None:
            return False
        self.giveaway = fresh
        return True

    @staticmethod
    def missing_permissions(channel: discord.abc.Messageable, perms: discord.Permissions) -> list[str]:
        """開獎時 bot 要讀原訊息、編輯並公告；回傳 perms 在 channel 缺少的權限名稱（中文），齊全時為空 list"""
        send = (
            ("send_messages_in_threads", "在討論串發送訊息")
            if isinstance(channel, discord.Thread)
            else ("send_messages", "發送訊息")
        )
        required = [("view_channel", "檢視頻道"), ("read_message_history", "讀取訊息歷史"), send]
        return [label for attr, label in required if not getattr(perms, attr)]

    async def auto_end(self):
        outcome = await self.finish()
        # 排程沒有人看回傳值，開獎沒完成或沒公告到都要留紀錄，否則訊息停在進行中卻查不到原因
        if outcome.status not in ("ok", "already_ended") or outcome.announce_failure:
            log.error(
                "giveaway auto end did not publish",
                extra={
                    "giveaway_id": self.giveaway.id,
                    "status": outcome.status,
                    "announce_failure": outcome.announce_failure,
                },
            )

    async def finish(self) -> GiveawayOutcome:
        """開獎並更新抽獎訊息、公告（到期自動開獎與後台提前結束共用）。抽獎已結束時不會再開一次。"""
        async with giveaway_lock(self.giveaway.id):
            if not self.reload():
                return GiveawayOutcome("not_found")
            embed = self.end_giveaway()
            if embed is None:
                return GiveawayOutcome("already_ended")
            return GiveawayOutcome("ok", await self.publish(embed))

    async def redraw(self, winner_id: int | None = None) -> GiveawayOutcome:
        """重抽並更新抽獎訊息、公告（`/giveaway redraw` 與後台共用）。winner_id 未指定時整批重抽。"""
        async with giveaway_lock(self.giveaway.id):
            if not self.reload():
                return GiveawayOutcome("not_found")
            if self.giveaway.is_on:
                return GiveawayOutcome("not_ended")
            old_winner = None
            if winner_id is not None:
                old_winner = self.sqldb.get_user_in_giveaway(self.giveaway.id, winner_id)
                if old_winner is None:
                    return GiveawayOutcome("not_participant")
                if not old_winner.is_winner:
                    return GiveawayOutcome("not_winner")
            embed = self.redraw_winner_giveaway(old_winner)
            return GiveawayOutcome("ok", await self.publish(embed), no_replacement=not self.new_winners_id)

    async def publish(self, embed: discord.Embed) -> str | None:
        """把結果更新到抽獎訊息並公告；回傳沒有公告的原因代碼，公告成功為 None。

        讀得到原訊息就更新 embed 並回覆公告；訊息被刪（NotFound）或沒有訊息 ID 就在原頻道發一般訊息；
        讀訊息時 Forbidden 或其他錯誤、頻道不在或不能發言則只回傳原因，不另發公告。
        """
        channel_id = self.giveaway.channel_id
        try:
            channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        except discord.NotFound:
            return "channel_missing"
        except discord.Forbidden:
            return "no_permission"
        except discord.HTTPException:
            log.warning(
                "giveaway publish: fetch channel failed", extra={"giveaway_id": self.giveaway.id}, exc_info=True
            )
            return "failed"

        message = None
        message_deleted = self.giveaway.message_id is None
        if self.giveaway.message_id:
            try:
                message = await channel.fetch_message(self.giveaway.message_id)
            except discord.NotFound:
                message_deleted = True
            except discord.Forbidden:
                return "no_permission"
            except discord.HTTPException:
                log.warning(
                    "giveaway publish: fetch message failed", extra={"giveaway_id": self.giveaway.id}, exc_info=True
                )
                return "failed"

        if message is None:
            if message_deleted:
                return await self._send(channel.send)
            return "failed"
        try:
            await message.edit(embed=embed, view=self)
        except discord.HTTPException:
            log.warning("giveaway publish: edit message failed", extra={"giveaway_id": self.giveaway.id}, exc_info=True)
        return await self._send(message.reply)

    def embed(self):
        description = self.giveaway.description if self.giveaway.description else "按下下方按鈕開始抽獎！"
        description += f"\n- 抽出人數：{self.giveaway.winner_count} 人"
        description += f"\n- 舉辦人：<@{self.giveaway.creator_id}>"
        description += f"\n- 結束時間：{_format_dt_seconds(self.deadline)}（{format_dt(self.deadline, 'R')}）"
        embed = BotEmbed.simple(title=self.giveaway.prize_name, description=description)
        embed.set_footer(text=f"抽獎ID：{self.giveaway.id}")
        return embed

    def result_embed(self, joiner_count: int):
        description = self.giveaway.description or "抽獎結束" if joiner_count else "沒有參加抽獎的用戶"
        description += f"\n- 中獎人數：{min(self.giveaway.winner_count, joiner_count)} / {joiner_count} 人"
        description += f"\n- 舉辦人：<@{self.giveaway.creator_id}>"
        description += f"\n- 結束時間：{_format_dt_seconds(self.giveaway.end_at)}"
        embed = BotEmbed.simple(title=self.giveaway.prize_name, description=description)
        embed.set_footer(text=f"抽獎ID：{self.giveaway.id}")
        return embed

    @staticmethod
    def _draw(candidates: list[GiveawayUser], count: int) -> list[int]:
        """依權重不重複抽出 count 人，候選人數不足時全數中獎"""
        if len(candidates) <= count:
            return [i.user_id for i in candidates]
        weights = np.array([i.user_weight for i in candidates], dtype=float)
        return np.random.choice(
            [i.user_id for i in candidates], size=count, replace=False, p=weights / weights.sum()
        ).tolist()

    def end_giveaway(self) -> discord.Embed | None:
        """開獎並回傳結果 embed；抽獎已結束時回傳 None"""
        if not self.giveaway.is_on:
            return None

        self.giveaway.end_at = nowtz().replace(microsecond=0)
        self.giveaway.is_on = False
        self.clear_items()
        self.stop()
        try:
            self.bot.scheduler.remove_job(self._job_id)
        except JobLookupError:
            pass

        joiner = list(self.sqldb.get_giveaway_users(self.giveaway.id))
        embed = self.result_embed(len(joiner))
        if joiner:
            winners_id = self._draw(joiner, self.giveaway.winner_count)
            self.new_winners_id = winners_id
            self.sqldb.set_giveaway_winner(self.giveaway.id, winners_id)
            embed.add_field(name="得獎者", value=", ".join(f"<@{i}>" for i in winners_id), inline=False)

        self.sqldb.merge(self.giveaway)
        return embed

    def redraw_winner_giveaway(self, old_winner: GiveawayUser | None = None):
        """重新抽獎：未指定 old_winner 時全部重抽，否則取消其資格並從其他人抽出一名替補"""
        if not old_winner:
            self.sqldb.reset_giveaway_winner(self.giveaway.id)
            redraw_count = self.giveaway.winner_count
            excluded_id = None
        else:
            redraw_count = 1
            excluded_id = old_winner.user_id
            old_winner.is_winner = False
            self.sqldb.merge(old_winner)

        joiner = self.sqldb.get_giveaway_users(self.giveaway.id)
        candidates = [i for i in joiner if not i.is_winner and i.user_id != excluded_id]
        winners_id = [i.user_id for i in joiner if i.is_winner]
        self.new_winners_id = self._draw(candidates, redraw_count)
        winners_id.extend(self.new_winners_id)
        self.sqldb.set_giveaway_winner(self.giveaway.id, winners_id)

        self.giveaway.redraw_count += 1
        self.sqldb.merge(self.giveaway)

        embed = self.result_embed(len(joiner))
        embed.add_field(name="得獎者", value=", ".join(f"<@{i}>" for i in winners_id) or "無", inline=False)
        embed.set_footer(text=f"抽獎ID：{self.giveaway.id}，重新抽獎第 {self.giveaway.redraw_count} 次")
        return embed

    def announcement(self) -> str:
        """開獎或重抽後要公告的文字，會 mention 新抽出的中獎者"""
        prize = discord.utils.escape_mentions(self.giveaway.prize_name)
        if not self.new_winners_id:
            return (
                f"抽獎「{prize}」已結束，沒有人參加"
                if not self.giveaway.redraw_count
                else f"抽獎「{prize}」重新抽獎：沒有可替補的參加者"
            )
        mentions = "、".join(f"<@{i}>" for i in self.new_winners_id)
        prefix = "🎉 重新抽獎：" if self.giveaway.redraw_count else "🎉 "
        return f"{prefix}恭喜 {mentions} 抽中「{prize}」！"

    async def _send(self, send: Callable[..., Awaitable]) -> str | None:
        """送出公告（send 是 channel.send 或 message.reply），只允許 ping 使用者；回傳失敗原因代碼"""
        try:
            await send(self.announcement(), allowed_mentions=GIVEAWAY_MENTIONS)
        except discord.Forbidden:
            return "no_permission"
        except discord.HTTPException:
            log.warning("giveaway announce failed", extra={"giveaway_id": self.giveaway.id}, exc_info=True)
            return "failed"
        return None

    async def announce(self, message: discord.Message):
        """回覆抽獎訊息公告中獎者，回傳失敗原因代碼"""
        return await self._send(message.reply)


class McServerSelect(discord.ui.Select):
    def __init__(self, servers: list[McsmServerSummary]):
        options = [
            discord.SelectOption(
                label=server.name if server.name else f"伺服器 {server.server_id}", value=server.server_id
            )
            for server in servers
        ]
        super().__init__(placeholder="選擇伺服器", min_values=1, max_values=1, options=options, row=2)

    async def callback(self, interaction: discord.Interaction):
        view: McServerPanel = self.view
        assert isinstance(self.values, list)
        view.server_id = self.values[0]
        view.enable_all_items()
        embed = view.embed()
        await interaction.response.edit_message(embed=embed, view=view)


class McServerPanel(BaseView):
    def __init__(self):
        super().__init__(timeout=600)
        self.server_id: str | None = None
        self.add_item(McServerSelect(mcsm_api.get_servers()))
        self.update_button = discord.ui.Button(
            label="更新伺服器", style=discord.ButtonStyle.success, disabled=True, row=1
        )
        self.update_button.callback = self.update_button_callback

    def _sync_update_button(self, server: McsmInstance | None):
        """只在伺服器有設定更新指令時顯示更新按鈕，且只有停止狀態可按。"""
        if self.is_finished():
            return
        has_update_command = server is not None and bool(server.config.updateCommand.strip())
        if has_update_command and self.update_button not in self.children:
            self.add_item(self.update_button)
        elif not has_update_command and self.update_button in self.children:
            self.remove_item(self.update_button)
        self.update_button.disabled = server is None or server.status != McsmInstanceStatus.Stopped

    async def _show_server(self, interaction: discord.Interaction, server: McsmInstance):
        self._sync_update_button(server)
        await interaction.edit_original_response(embed=server.embed(), view=self)

    async def on_timeout(self):
        self.clear_items()
        try:
            if not self.server_id:
                await self.message.delete()
            else:
                await self.message.edit(view=self)
        except discord.errors.NotFound:
            pass
        self.stop()

    def embed(self):
        if not self.server_id:
            return BotEmbed.simple("請選擇伺服器", "使用下方的選單來選擇伺服器")
        server = mcsm_api.get_server_detail(self.server_id)
        self._sync_update_button(server)
        if not server:
            return BotEmbed.simple("伺服器未找到", "請確認伺服器ID是否正確")

        embed = server.embed()
        return embed

    @discord.ui.button(label="啟動伺服器", style=discord.ButtonStyle.primary, disabled=True)
    async def start_button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.defer()
        if not self.server_id:
            await interaction.followup.send("請先選擇伺服器", ephemeral=True)
            return

        if server := mcsm_api.get_server_detail(self.server_id):
            await self._show_server(interaction, server)
            if server.status == McsmInstanceStatus.Running:
                await interaction.followup.send("🟢伺服器已經在運行中", ephemeral=True)
                return
            elif server.status == McsmInstanceStatus.Busy:
                await interaction.followup.send("⚪伺服器忙碌中，請稍後再試", ephemeral=True)
                return
            elif server.status == McsmInstanceStatus.Stopped:
                mcsm_api.excute_action(self.server_id, McsmServerAction.Start)
                await interaction.followup.send("🟡已發送開啟指令，伺服器正在啟動...", ephemeral=True)

                server = mcsm_api.get_server_detail(self.server_id)
                await self._show_server(interaction, server)
                for _ in range(20):
                    await asyncio.sleep(10)
                    server = mcsm_api.get_server_detail(self.server_id)
                    if server and server.status == McsmInstanceStatus.Running:
                        await interaction.followup.send("🟢伺服器已開啟", ephemeral=True)
                        await self._show_server(interaction, server)
                        return

        await interaction.followup.send("伺服器啟動超時，請確認伺服器狀態", ephemeral=True)

    @discord.ui.button(label="關閉伺服器", style=discord.ButtonStyle.danger, disabled=True)
    async def stop_button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.defer()
        if not self.server_id:
            await interaction.followup.send("請先選擇伺服器", ephemeral=True)
            return

        if server := mcsm_api.get_server_detail(self.server_id):
            await self._show_server(interaction, server)
            if server.status == McsmInstanceStatus.Stopped:
                await interaction.followup.send("🛑伺服器已處於關閉狀態", ephemeral=True)
                return
            elif server.status == McsmInstanceStatus.Busy:
                await interaction.followup.send("⚪伺服器忙碌中，請稍後再試", ephemeral=True)
                return
            elif server.status == McsmInstanceStatus.Running:
                mcsm_api.excute_action(self.server_id, McsmServerAction.Stop)
                await interaction.followup.send("🟠伺服器正在關閉...", ephemeral=True)

                server = mcsm_api.get_server_detail(self.server_id)
                await self._show_server(interaction, server)
                for _ in range(20):
                    await asyncio.sleep(10)
                    server = mcsm_api.get_server_detail(self.server_id)
                    if server and server.status == McsmInstanceStatus.Stopped:
                        await interaction.followup.send("🛑伺服器已關閉", ephemeral=True)
                        await self._show_server(interaction, server)
                        return

        await interaction.followup.send("伺服器關閉超時，請確認伺服器狀態", ephemeral=True)

    async def update_button_callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        server = mcsm_api.get_server_detail(self.server_id)
        if not server:
            await interaction.followup.send("伺服器未找到", ephemeral=True)
            return

        await self._show_server(interaction, server)
        if not server.config.updateCommand.strip():
            await interaction.followup.send("此伺服器沒有設定更新指令", ephemeral=True)
            return
        if server.status != McsmInstanceStatus.Stopped:
            await interaction.followup.send("只有伺服器停止運行時才能更新", ephemeral=True)
            return

        mcsm_api.update_server(self.server_id)
        await interaction.followup.send("🔄已發送更新指令，伺服器正在更新...", ephemeral=True)

        # interaction token 15 分鐘後失效，輪詢要在那之前結束
        for _ in range(80):
            await asyncio.sleep(10)
            server = mcsm_api.get_server_detail(self.server_id)
            if server:
                await self._show_server(interaction, server)
                if server.status != McsmInstanceStatus.Busy:
                    # MCSManager 更新失敗時同樣回到停止狀態，API 無法區分成敗
                    await interaction.followup.send("✅更新流程已結束，結果請查看 MCSManager 終端輸出", ephemeral=True)
                    return

        await interaction.followup.send("更新仍未結束，請到 MCSManager 確認進度", ephemeral=True)

    @discord.ui.button(label="取得IP位置", style=discord.ButtonStyle.secondary, disabled=True)
    async def ip_button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.defer()
        if not self.server_id:
            await interaction.followup.send("請先選擇伺服器", ephemeral=True)
            return

        if server := mcsm_api.get_server_detail(self.server_id):
            port = server.port
            suffix = f":{port}" if port else ""
            if port == 25565:
                suffix = ":25565（預設連接埠可省略）"

            radmin_ip = find_radmin_vpn_network()
            netbird_ip = find_netbird_network()

            radmin_line = f"Radmin VPN：`{radmin_ip}{suffix}`" if radmin_ip else "Radmin VPN：找不到 Radmin VPN IP"
            netbird_line = f"NetBird：`{netbird_ip}{suffix}`" if netbird_ip else "NetBird：找不到 NetBird IP"

            await interaction.followup.send(f"{radmin_line}\n{netbird_line}")
        else:
            await interaction.followup.send("伺服器未找到", ephemeral=True)


class TicketChannelView(BaseView):
    """私人頻道置頂操作訊息的按鈕：開啟中是鎖定；鎖定後換成重開與刪除。custom_id 帶頻道 ID，重啟後由 bot_event 重新載入。

    按鈕權限照規格的對照表（`starlib.tickets.allowed_ticket_actions`），沒有權限只有本人看得到提示。
    """

    def __init__(self, channel_id: int, locked: bool):
        super().__init__(timeout=None)
        if locked:
            self.add_item(TicketActionButton("reopen", channel_id))
            self.add_item(TicketActionButton("delete", channel_id))
        else:
            self.add_item(TicketActionButton("lock", channel_id))


_TICKET_BUTTONS = {
    "lock": ("鎖定頻道", discord.ButtonStyle.secondary),
    "reopen": ("重新開啟", discord.ButtonStyle.primary),
    "delete": ("刪除頻道", discord.ButtonStyle.danger),
}
_TICKET_DENIED = {
    "lock": "只有頻道建立者、這個大廳的管理身分組或有管理頻道權限的人可以鎖定",
    "reopen": "只有這個大廳的管理身分組或有管理頻道權限的人可以重新開啟",
    "delete": "只有這個大廳的管理身分組或有管理頻道權限的人可以刪除",
}


def ticket_action_error_text(e: TicketActionError) -> str:
    """鎖定、重開、刪除失敗時只給本人看的說明。"""
    match e.code:
        case "not_found" | "channel_gone":
            return "找不到這個私人頻道的紀錄"
        case "forbidden":
            return "你已經沒有這個動作的權限（大廳設定可能剛被修改）"
        case "bot_missing_permission":
            return "我缺少這個頻道的 Manage Roles 或 Manage Channels 權限，請通知管理員"
        case "discord_error":
            return f"操作失敗：{e.message}"
        case _:
            return "操作失敗，請稍後再試"


async def _ticket_reply(interaction: discord.Interaction, text: str) -> None:
    """只給本人看的回覆；已 defer 或已回應過時改用 followup。"""
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def _ticket_allowed(interaction: discord.Interaction, action: str, channel_id: int) -> bool:
    """先在鎖外檢查按的人能不能做這個動作，不能時立刻回只有本人看得到的提示（動作本身會在鎖內再檢查一次）。"""
    from ..ticket_channel import member_ticket_actions

    member = interaction.user
    if not isinstance(member, discord.Member) or action not in member_ticket_actions(
        interaction.guild, channel_id, member
    ):
        await _ticket_reply(interaction, _TICKET_DENIED[action])
        return False
    return True


async def _ticket_guard(interaction: discord.Interaction, run: Callable[[], Awaitable[None]]) -> None:
    """執行按鈕流程；`TicketActionError` 以外的例外記 log 並回「操作失敗」，按鈕不會停在「思考中」。"""
    from ..ticket_channel import TicketActionError

    try:
        await run()
    except TicketActionError as e:
        await _ticket_reply(interaction, ticket_action_error_text(e))
    except Exception:
        log.exception("Ticket button failed", extra={"channel_id": interaction.channel_id})
        try:
            await _ticket_reply(interaction, "操作失敗，請稍後再試")
        except discord.HTTPException:
            log.exception("Ticket button: failed to reply")


class TicketActionButton(discord.ui.Button):
    def __init__(self, action: str, channel_id: int):
        label, style = _TICKET_BUTTONS[action]
        super().__init__(label=label, style=style, custom_id=f"ticket_{action}_{channel_id}")
        self.action = action
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction):
        await _ticket_guard(interaction, lambda: self._run(interaction))

    async def _run(self, interaction: discord.Interaction):
        # 流程在 ticket_channel（它依賴本模組的 view，放函式內 import 避免循環）
        from starlib.moderation import audit_reason

        from ..ticket_channel import lock_ticket, reopen_ticket

        if not await _ticket_allowed(interaction, self.action, self.channel_id):
            return
        if self.action == "delete":
            await interaction.response.send_message(
                "確定要刪除這個私人頻道嗎？頻道與對話都會刪除，對話無法復原。",
                view=TicketDeleteConfirmView(self.channel_id),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        guild, actor = interaction.guild, interaction.user
        if self.action == "lock":
            reason = audit_reason(actor, "鎖定私人頻道", via_dashboard=False)
            state = await lock_ticket(guild, self.channel_id, actor, reason, check_member=True)
        else:
            reason = audit_reason(actor, "重新開啟私人頻道", via_dashboard=False)
            state = await reopen_ticket(guild, self.channel_id, actor, reason, check_member=True)
        if state.changed:
            text = "已鎖定頻道" if state.status == "locked" else "已重新開啟頻道"
        else:
            text = "頻道已經是鎖定狀態" if state.status == "locked" else "頻道已經是開啟狀態"
        await interaction.followup.send(text, ephemeral=True)


class TicketDeleteConfirmView(BaseView):
    """刪除私人頻道的二次確認（只有按刪除的人看得到）。"""

    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    @discord.ui.button(label="確認刪除（對話無法復原）", style=discord.ButtonStyle.danger)
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction):
        await _ticket_guard(interaction, lambda: self._run(interaction))

    async def _run(self, interaction: discord.Interaction):
        from starlib.moderation import audit_reason

        from ..ticket_channel import delete_ticket

        if not await _ticket_allowed(interaction, "delete", self.channel_id):
            return
        await interaction.response.edit_message(content="正在刪除頻道……", view=None)
        member = interaction.user
        reason = audit_reason(member, "刪除私人頻道", via_dashboard=False)
        await delete_ticket(interaction.guild, self.channel_id, reason, member=member)


class TicketLobbyView(BaseView):
    def __init__(self, channel_id: int, label: str | None = None, emoji: str | None = None):
        super().__init__(timeout=None)
        self.add_item(self.CreateTicketButton(channel_id, label, emoji))

    class CreateTicketButton(discord.ui.Button):
        def __init__(self, channel_id: int, label: str | None = None, emoji: str | None = None):
            super().__init__(
                label=label or DEFAULT_BUTTON_LABEL,
                emoji=discord.PartialEmoji.from_str(emoji) if emoji else None,
                style=discord.ButtonStyle.primary,
                custom_id=f"create_ticket_{channel_id}",
            )

        async def callback(self, interaction: discord.Interaction):
            # 開單流程在 ticket_lobby（它依賴本模組的 view，放函式內 import 避免循環）
            from ..ticket_lobby import TicketOpenError, open_ticket

            await interaction.response.defer(ephemeral=True)
            try:
                channel = await open_ticket(interaction.guild, interaction.channel_id, interaction.user)
            except TicketOpenError as e:
                await interaction.followup.send(ticket_open_refusal_text(e), ephemeral=True)
                return
            await interaction.followup.send(f"已建立私人頻道，請前往{channel.mention}進行對話", ephemeral=True)


def ticket_open_refusal_text(e: TicketOpenError) -> str:
    """開單被拒時只給本人看的說明。"""
    match e.code:
        case "already_open":
            return f"你在這個大廳已經有私人頻道了：<#{e.existing_channel_id}>"
        case "full":
            return "這個大廳的私人頻道目前已額滿，請稍後再試"
        case "lobby_removed":
            return "這個大廳已停止開單"
        case "lobby_invalid":
            return "這個大廳目前無法開單，請通知管理員檢查大廳設定"
        case "discord_error":
            return f"建立私人頻道失敗，請通知管理員檢查我的權限：{e.message}"
        case _:
            return "建立私人頻道失敗，請稍後再試"


class VIPApplicationForm(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="VIP申請表單")
        self.add_item(
            discord.ui.InputText(label="請輸入你希望的VIP等級", style=discord.InputTextStyle.short, required=False)
        )
        self.add_item(discord.ui.InputText(label="請輸入你的備註", style=discord.InputTextStyle.long, required=False))

    async def callback(self, interaction: discord.Interaction):
        vip_level = self.children[0].value
        remarks = self.children[1].value
        form = HappycampApplicationForm(
            discord_id=interaction.user.id,
            content=f"申請VIP等級：{vip_level}\n備註：{remarks}",
            submitted_at=nowtz(),
            change_vip_level=vip_level,
        )
        sqldb.add(form)

        channel = interaction.client.get_channel(vip_admin_channel)
        if channel:
            await channel.send(embed=form.embed())
        else:
            log.warning("無法找到VIP申請審核頻道，請確認頻道ID是否正確")

        await interaction.response.send_message("申請提交完成", ephemeral=True)


class VIPView(BaseView):
    def __init__(self):
        super().__init__()

    @discord.ui.button(label="取得當前等級", style=discord.ButtonStyle.primary)
    async def button_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        vip = sqldb.get_vip(interaction.user.id)
        if not vip:
            await interaction.response.send_message("你無法使用此功能", ephemeral=True)
            return

        description = f"- VIP等級：{vip.vip_level}\n- 取得時間：{vip.created_at}"
        embed = BotEmbed.general("VIP系統", title=f"{interaction.user.name} 的VIP資訊", description=description)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="申請更高等級", style=discord.ButtonStyle.primary)
    async def button2_callback(self, button: discord.ui.Button, interaction: discord.Interaction):
        vip = sqldb.get_vip(interaction.user.id)
        if not vip:
            await interaction.response.send_message("你無法使用此功能", ephemeral=True)
            return

        await interaction.response.send_modal(VIPApplicationForm())


class VIPAuditView(BaseView):
    def __init__(
        self,
        form: HappycampApplicationForm,
    ):
        super().__init__()
        self.form = form

    async def on_timeout(self):
        try:
            await self.message.delete()
        except discord.errors.NotFound:
            pass
        self.stop()

    @discord.ui.button(label="通過", style=discord.ButtonStyle.success)
    async def approve_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        remark = self.FormRemark()
        await interaction.response.send_modal(remark)
        if await remark.wait():
            self.form.review_comment = remark.children[0].value
            self.form.status = 1
            self.form.reviewed_at = nowtz()
            self.form.reviewer_id = interaction.user.id
            sqldb.merge(self.form)
            await interaction.edit_original_message(embed=self.form.embed())
            await interaction.followup.send(content="已通過申請", ephemeral=True)

            if self.form.change_vip_level is not None:
                vip = sqldb.get_vip(self.form.discord_id)
                if not vip:
                    vip = HappycampVIP(
                        discord_id=self.form.discord_id,
                        vip_level=self.form.change_vip_level,
                        created_at=nowtz(),
                        updated_at=nowtz(),
                    )
                else:
                    vip.vip_level = self.form.change_vip_level
                    vip.updated_at = nowtz()

                sqldb.merge(vip)

                vip_channels = sqldb.get_vip_channels()
                member = interaction.guild.get_member(self.form.discord_id)
                assert member is not None, "會員不存在於伺服器中"
                for vip_c in vip_channels:
                    channel = interaction.guild.get_channel(vip_c.channel_id)
                    if not channel:
                        log.error("VIP頻道不存在，無法更新權限", extra={"channel_id": vip_c.channel_id})
                        continue

                    overwrite = channel.overwrites_for(member)
                    if vip.vip_level >= vip_c.vip_level and overwrite.view_channel is not True:
                        await channel.set_permissions(
                            member, overwrite=discord.PermissionOverwrite(view_channel=True, send_messages=True)
                        )
                    elif overwrite.view_channel is True:
                        await channel.set_permissions(member, overwrite=None)
                # user = interaction.client.get_user(self.form.discord_id)
                # if user:
                #     try:
                #         await user.send(f"你的VIP等級已被提升至 {self.form.change_vip_level}！")
                #     except Exception as e:
                #         log.error(f"無法傳送VIP等級提升通知給用戶 {self.form.discord_id}：{e}")

        else:
            await interaction.response.send_message("已取消審核", ephemeral=True)

    @discord.ui.button(label="拒絕", style=discord.ButtonStyle.danger)
    async def deny_button(self, button: discord.ui.Button, interaction: discord.Interaction):
        remark = self.FormRemark()
        await interaction.response.send_modal(remark)
        if await remark.wait():
            self.form.review_comment = remark.children[0].value
            self.form.status = 2
            self.form.reviewed_at = nowtz()
            self.form.reviewer_id = interaction.user.id
            sqldb.merge(self.form)
            await interaction.edit_original_message(embed=self.form.embed())
            await interaction.followup.send(content="已拒絕申請", ephemeral=True)
        else:
            await interaction.response.send_message("已取消審核", ephemeral=True)

    class FormRemark(discord.ui.Modal):
        def __init__(self):
            super().__init__(title="審核意見")
            self.add_item(
                discord.ui.InputText(label="請輸入審核意見", style=discord.InputTextStyle.long, required=False)
            )

        async def callback(self, interaction: discord.Interaction):
            await interaction.response.send_message("已填入審核意見", ephemeral=True)


class OwnerOnlyView(BaseView):
    """只允許發起者操作的 View，逾時後停用所有元件"""

    def __init__(self, owner_id: int, timeout: float = 60):
        super().__init__(timeout=timeout, disable_on_timeout=True)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("只有發起指令的人可以操作", ephemeral=True)
            return False
        return True


class MusicPlaylistSelect(discord.ui.Select):
    def __init__(self, options: list[discord.SelectOption]):
        super().__init__(placeholder="選擇要播放的歌單", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        view: MusicPlaylistSelectView = self.view
        assert isinstance(self.values, list)
        view.disable_all_items()
        view.stop()
        await view.on_select(interaction, int(self.values[0]))


class MusicPlaylistSelectView(OwnerOnlyView):
    """
    個人歌單下拉選單
    :param playlists: (歌單 id, 名稱, 歌曲數) 清單，最多 25 筆
    :param on_select: 選擇後呼叫的 coroutine，參數為 (interaction, 歌單 id)
    """

    def __init__(
        self,
        owner_id: int,
        playlists: list[tuple[int, str, int]],
        on_select: Callable[[discord.Interaction, int], Awaitable[None]],
    ):
        super().__init__(owner_id)
        self.on_select = on_select
        options = [
            discord.SelectOption(label=name[:100], value=str(playlist_id), description=f"{count} 首")
            for playlist_id, name, count in playlists
        ]
        self.add_item(MusicPlaylistSelect(options))


class ConfirmView(OwnerOnlyView):
    """確認／取消按鈕，結果存於 self.confirmed"""

    def __init__(self, owner_id: int, confirm_label: str = "確認"):
        super().__init__(owner_id, timeout=30)
        self.confirmed: bool | None = None
        self.children[0].label = confirm_label

    @discord.ui.button(label="確認", style=discord.ButtonStyle.danger)
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.confirmed = True
        self.disable_all_items()
        await interaction.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.confirmed = False
        self.disable_all_items()
        await interaction.response.edit_message(view=self)
        self.stop()
