"""`/大撈油水杯`：群內查詢隊伍、賽程、戰績與自己的隊伍。資料一律來自賽事網站。"""

import logging
from collections.abc import Callable

import discord
from discord.commands import SlashCommandGroup

from starlib.cup_embeds import (
    NO_SEASON,
    SCHEDULE_TBD,
    event_by_id,
    event_teams,
    my_signups_embed,
    schedule_embed,
    solo_embed,
    standings_embed,
    team_embed,
)
from starlib.cup_site import CupFeed, CupSite, CupSiteUnavailable, HttpCupSite
from starlib.identity.client import AccountDirectory, DirectoryUnavailable
from starlib.identity.resolver import get_directory
from starlib.settings import get_settings

from ..extension import Cog_Extension

log = logging.getLogger(__name__)
NOT_CONFIGURED = "此功能未設定"
SITE_UNAVAILABLE = "網站暫時連不上，請稍後再試"
DIRECTORY_UNAVAILABLE = "暫時無法查詢，請稍後再試"
UNLINKED = "你還沒綁定 Discord，到 {url} 綁定後再查。"
SUSPENDED = "帳號無法使用"
NO_SIGNUP = "你在這一屆還沒有報名，到 {url} 報名。"
PICK_TEAM = "請再選一支隊伍"
NOT_FOUND = "找不到這個{what}"
_CHOICES = 25
_NAME_LIMIT = 100

_guild_id = get_settings().CUP_GUILD_ID


async def _event_choices(ctx: discord.AutocompleteContext):
    feed = ctx.bot.get_cog("CupQuery").known_feed()
    typed = (ctx.value or "").lower()
    events = [e for e in (feed["events"] if feed else []) if typed in e["name"].lower()]
    return [discord.OptionChoice(name=e["name"][:_NAME_LIMIT], value=str(e["id"])) for e in events[:_CHOICES]]


async def _team_choices(ctx: discord.AutocompleteContext):
    feed = ctx.bot.get_cog("CupQuery").known_feed()
    selected = ctx.options.get("項目")
    if feed is None or not str(selected).isdecimal():
        return []
    event = event_by_id(feed, int(selected))
    if event is None or event["mode"] == "solo":
        return []
    typed = (ctx.value or "").lower()
    teams = [t for t in event_teams(feed, int(selected)) if typed in t["name"].lower()]
    return [discord.OptionChoice(name=t["name"][:_NAME_LIMIT], value=str(t["id"])) for t in teams[:_CHOICES]]


class _OnlyCaller(Exception):
    """查詢結果只給本人看，不在頻道留下訊息。"""


class CupQuery(Cog_Extension):
    cup_cmd = SlashCommandGroup(
        "大撈油水杯",
        "查詢大撈油水杯的隊伍、賽程與戰績",
        guild_ids=[_guild_id] if _guild_id else None,
    )

    def __init__(self, bot, site: CupSite | None, directory: AccountDirectory, auth_url: str):
        super().__init__(bot)
        self.site = site
        self.directory = directory
        self.auth_url = auth_url.rstrip("/")
        self.last_feed: CupFeed | None = None

    def known_feed(self) -> CupFeed | None:
        """autocomplete 用的最後一份名單，不在打字時呼叫網站。"""
        if self.last_feed is not None:
            return self.last_feed
        sync = self.bot.get_cog("CupSync")
        return getattr(sync, "last_feed", None)

    async def _private(self, ctx: discord.ApplicationContext, text: str):
        """先收掉公開的「思考中」，再只對本人回覆，頻道不留下任何訊息。"""
        await ctx.interaction.delete_original_response()
        await ctx.followup.send(text, ephemeral=True)

    async def _answer(
        self, ctx: discord.ApplicationContext, build: Callable[[CupFeed], tuple[str | None, discord.Embed | None]]
    ):
        if self.site is None:
            await ctx.respond(NOT_CONFIGURED, ephemeral=True)
            return
        await ctx.defer()
        try:
            feed = await self.site.fetch_feed()
        except CupSiteUnavailable:
            await self._private(ctx, SITE_UNAVAILABLE)
            return
        self.last_feed = feed
        try:
            text, embed = (NO_SEASON, None) if feed["season"] is None else build(feed)
        except _OnlyCaller as reply:
            await self._private(ctx, str(reply))
            return
        await ctx.interaction.edit_original_response(content=text, embeds=[embed] if embed else [])

    @staticmethod
    def _event_id(feed: CupFeed, value: str | None) -> int | None | str:
        """None 代表沒有指定；找不到時回 'missing'。"""
        if not value:
            return None
        if value.isdecimal() and event_by_id(feed, int(value)):
            return int(value)
        return "missing"

    @cup_cmd.command(description="查看隊伍名單")
    async def 隊伍(
        self,
        ctx: discord.ApplicationContext,
        event: discord.Option(str, name="項目", description="比賽項目", autocomplete=_event_choices),
        team: discord.Option(
            str, name="隊伍", description="隊名，Solo 賽不用選", required=False, autocomplete=_team_choices
        ) = None,
    ):
        def build(feed: CupFeed):
            event_id = self._event_id(feed, event)
            selected = event_by_id(feed, event_id) if isinstance(event_id, int) else None
            if selected and selected["mode"] == "solo":
                return None, solo_embed(feed, selected)
            if not team:
                if selected:
                    raise _OnlyCaller(PICK_TEAM)
                return NOT_FOUND.format(what="項目"), None
            found = next(
                (t for t in feed["teams"] if team.isdecimal() and t["id"] == int(team) and t["eventId"] == event_id),
                None,
            )
            if found is None:
                return NOT_FOUND.format(what="隊伍"), None
            return None, team_embed(feed, found)

        await self._answer(ctx, build)

    @cup_cmd.command(description="查看賽程與比分")
    async def 賽程(
        self,
        ctx: discord.ApplicationContext,
        event: discord.Option(
            str, name="項目", description="只看這個項目", required=False, autocomplete=_event_choices
        ) = None,
    ):
        def build(feed: CupFeed):
            event_id = self._event_id(feed, event)
            if event_id == "missing":
                return NOT_FOUND.format(what="項目"), None
            embed = schedule_embed(feed, event_id)
            return (SCHEDULE_TBD, None) if embed is None else (None, embed)

        await self._answer(ctx, build)

    @cup_cmd.command(description="查看戰績排名")
    async def 戰績(
        self,
        ctx: discord.ApplicationContext,
        event: discord.Option(
            str, name="項目", description="只看這個項目", required=False, autocomplete=_event_choices
        ) = None,
    ):
        def build(feed: CupFeed):
            event_id = self._event_id(feed, event)
            if event_id == "missing":
                return NOT_FOUND.format(what="項目"), None
            embed = standings_embed(feed, event_id)
            return (SCHEDULE_TBD, None) if embed is None else (None, embed)

        await self._answer(ctx, build)

    @cup_cmd.command(description="查看你在這一屆的隊伍與報名")
    async def 我的隊伍(self, ctx: discord.ApplicationContext):
        if self.site is None:
            await ctx.respond(NOT_CONFIGURED, ephemeral=True)
            return
        await ctx.defer()
        try:
            feed = await self.site.fetch_feed()
        except CupSiteUnavailable:
            await self._private(ctx, SITE_UNAVAILABLE)
            return
        self.last_feed = feed
        if feed["season"] is None:
            await ctx.interaction.edit_original_response(content=NO_SEASON)
            return
        try:
            account = await self.directory.find_by_discord(ctx.author.id)
        except DirectoryUnavailable:
            await self._private(ctx, DIRECTORY_UNAVAILABLE)
            return
        if account is None:
            await self._private(ctx, UNLINKED.format(url=f"{self.auth_url}/account"))
            return
        if account.suspended:
            await self._private(ctx, SUSPENDED)
            return
        account_id = str(account.account_id)
        solo = {event["id"] for event in feed["events"] if event["mode"] == "solo"}
        embeds = [
            team_embed(feed, team)
            for team in feed["teams"]
            if team["eventId"] not in solo and any(member["accountId"] == account_id for member in team["members"])
        ]
        signups = my_signups_embed(feed, account_id)
        if signups:
            embeds.insert(0, signups)
        if not embeds:
            await self._private(ctx, NO_SIGNUP.format(url=feed["siteUrl"]))
            return
        await ctx.interaction.edit_original_response(embeds=embeds[:10])


def setup(bot):
    settings = get_settings()
    if not settings.CUP_GUILD_ID:
        log.warning("大撈油水杯查詢指令已關閉，缺少設定 CUP_GUILD_ID")
        return
    site = None
    if settings.CUP_SITE_URL and settings.CUP_SITE_TOKEN:
        site = HttpCupSite(settings.CUP_SITE_URL, settings.CUP_SITE_TOKEN)
    bot.add_cog(CupQuery(bot, site, get_directory(), settings.AUTH_PUBLIC_URL))
