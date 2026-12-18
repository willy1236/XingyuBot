import asyncio
import logging
import subprocess
from datetime import datetime, timedelta

import discord
import nmap
from apscheduler.triggers.date import DateTrigger
from discord.ext import commands
from pydantic import ValidationError

from starlib import guild_features, runtime, sclient, sqldb, twitch_enforcement, utils, website_stats
from starlib.ai_chat import log as ai_log
from starlib.ai_chat import safety_events as ai_safety_events
from starlib.ai_chat import topics as ai_topics
from starlib.database import (
    APIType,
    NotifyChannelType,
    NotifyCommunityType,
    UserIPDetails,
    UsersCountRecord,
    VoiceTime,
)
from starlib.exceptions import APINetworkError
from starlib.instance import *
from starlib.providers.social.models import YoutubeVideo
from starlib.settings import get_settings

from ..bot import DiscordBot
from ..extension import Cog_Extension
from ..uiElement.view import GiveawayView

log = logging.getLogger(__name__)
voice_times: dict[int, dict[int, timedelta]] = {}


def _is_older_than_one_day(created_at: datetime) -> bool:
    return utils.nowtz() - created_at > timedelta(days=1)


async def settle_website_link_rate():
    """結算已結束的週的析域帳號連結狀態；auth server 不可用時留待下一小時。"""
    try:
        await website_stats.settle_weeks()
    except Exception:
        log.exception("settle_website_link_rate failed")


async def purge_twitch_enforcement_log():
    """刪除超過保留期限的 Twitch 聊天室執法紀錄。"""
    try:
        deleted = await asyncio.to_thread(twitch_enforcement.purge_expired)
    except Exception:
        log.exception("purge_twitch_enforcement_log failed")
    else:
        if deleted:
            log.info("已清除 %s 筆過期的 Twitch 執法紀錄", deleted)


async def purge_ai_message_log():
    """刪除超過保留期限的 AI 對話紀錄。"""
    try:
        deleted = await asyncio.to_thread(ai_log.purge_expired)
    except Exception:
        log.exception("purge_ai_message_log failed")
    else:
        if deleted:
            log.info("已清除 %s 筆過期的 AI 對話紀錄", deleted)


async def purge_ai_safety_event():
    """刪除超過保留期限的 AI 可疑事件。"""
    try:
        deleted = await asyncio.to_thread(ai_safety_events.purge_expired)
    except Exception:
        log.exception("purge_ai_safety_event failed")
    else:
        if deleted:
            log.info("已清除 %s 筆過期的 AI 可疑事件", deleted)


def _member_names(guild_id: int, user_id: int) -> list[str]:
    """話題分析要遮掉的名稱；成員已離開伺服器時用快取裡的帳號資料。"""
    bot = sclient.bot
    assert bot is not None
    guild = bot.get_guild(guild_id)
    member = guild.get_member(user_id) if guild is not None else None
    if member is not None:
        names = [member.display_name, member.global_name, member.name]
    else:
        user = bot.get_user(user_id)
        names = [] if user is None else [user.global_name, user.name]
    return [n for n in names if n]


async def analyze_ai_topics():
    """收攏 AI 對話話題並分析一個。"""
    # 快取沒好時成員名稱查不到，送出的內容會整批沒遮到名稱
    if sclient.bot is None or not sclient.bot.is_ready():
        return
    try:
        await ai_topics.run_once(_member_names)
    except Exception:
        log.exception("analyze_ai_topics failed")


async def purge_ai_topic():
    """刪除超過保留期限的 AI 話題分析。"""
    try:
        deleted = await asyncio.to_thread(ai_topics.purge_expired)
    except Exception:
        log.exception("purge_ai_topic failed")
    else:
        if deleted:
            log.info("已清除 %s 筆過期的 AI 話題分析", deleted)


class task(Cog_Extension):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._started = False

    def _add_job(self, credential: tuple[APIType, int], func, *args, **kwargs):
        """憑證未設定時不登記；缺憑證的關閉清單在 runtime 初始化時已寫出，這裡不另記 log。"""
        if runtime.is_configured(*credential):
            self.bot.scheduler.add_job(func, *args, **kwargs)

    @commands.Cog.listener()
    async def on_ready(self):
        # gateway 重新 identify 時 on_ready 會再觸發，排程與抽獎只註冊一次
        if self._started:
            return
        self._started = True
        scheduler = self.bot.scheduler
        if not debug_mode:
            # 即時通知 - 保留misfire_grace_time
            self._add_job(
                (APIType.CWA, 1),
                self.forecast_update,
                "cron",
                id="forecast_update",
                name="天氣預報",
                hour="0/3",
                minute=0,
                second=1,
                misfire_grace_time=60,
            )
            self._add_job(
                (APIType.CWA, 1),
                self.weather_check,
                "cron",
                id="weather_check",
                name="天氣觀測",
                minute="20,35",
                second=30,
                misfire_grace_time=60,
            )
            self._add_job(
                (APIType.ApexStatue, 1),
                self.apex_map_rotation,
                "cron",
                id="apex_map_rotation",
                name="Apex 地圖輪替",
                minute="0/15",
                second=10,
                misfire_grace_time=60,
            )
            self._add_job(
                (APIType.CWA, 1),
                self.earthquake_check,
                "interval",
                id="earthquake_check",
                name="地震報告",
                minutes=3,
                misfire_grace_time=60,
            )
            self._add_job(
                (APIType.CWA, 1),
                self.weather_warning_check,
                "interval",
                id="weather_warning_check",
                name="天氣特報",
                minutes=15,
                misfire_grace_time=120,
            )
            # scheduler.add_job(self.typhoon_warning_check, "cron", minute="0/15", second=30, jitter=30, misfire_grace_time=40)
            self._add_job(
                (APIType.Google, 1),
                self.youtube_video,
                "interval",
                id="youtube_video",
                name="YouTube 影片通知",
                minutes=5,
                jitter=30,
                misfire_grace_time=40,
            )
            self._add_job(
                (APIType.Twitch, 1),
                self.twitch_live,
                "interval",
                id="twitch_live",
                name="Twitch 開台通知",
                minutes=4,
                misfire_grace_time=20,
            )
            self._add_job(
                (APIType.Twitch, 1),
                self.twitch_video,
                "interval",
                id="twitch_video",
                name="Twitch 影片通知",
                minutes=10,
                misfire_grace_time=40,
            )
            self._add_job(
                (APIType.Twitch, 1),
                self.twitch_clip,
                "interval",
                id="twitch_clip",
                name="Twitch 剪輯通知",
                minutes=5,
                misfire_grace_time=40,
            )
            self._add_job(
                (APIType.Rettiwt, 1),
                self.notify_twitter_tweet_updates,
                "interval",
                id="twitter_tweets",
                name="X 推文通知",
                minutes=10,
                misfire_grace_time=40,
            )

            # 背景刷新 - 保留 jitter
            self._add_job(
                (APIType.Google, 4),
                refresh_yt_push,
                "cron",
                id="refresh_yt_push",
                name="YouTube 推播訂閱續約",
                hour="2/12",
                minute=0,
                second=0,
                jitter=300,
            )
            scheduler.add_job(
                refresh_ip_last_seen_arp,
                "cron",
                id="refresh_ip_last_seen_arp",
                name="IP 最後出現時間（ARP）",
                minute="0/20",
                second=0,
                jitter=60,
                misfire_grace_time=90,
            )
            scheduler.add_job(
                refresh_ip_last_seen_nmap,
                "cron",
                id="refresh_ip_last_seen_nmap",
                name="IP 最後出現時間（nmap）",
                minute="0/15",
                second=0,
                jitter=60,
                misfire_grace_time=90,
            )
            scheduler.add_job(
                self.save_voice_time,
                "cron",
                id="save_voice_time",
                name="語音時數存檔",
                hour="0/1",
                minute="0/30",
                second=0,
                jitter=60,
                misfire_grace_time=90,
            )
            scheduler.add_job(
                refresh_db_cache,
                "cron",
                id="refresh_db_cache",
                name="語音時數快取重建",
                hour="0/2",
                minute=0,
                second=0,
                jitter=60,
                misfire_grace_time=90,
            )
            scheduler.add_job(
                purge_twitch_enforcement_log,
                "cron",
                id="purge_twitch_enforcement_log",
                name="Twitch 執法紀錄到期清除",
                hour=4,
                minute=10,
                second=0,
                jitter=300,
                misfire_grace_time=3600,
                max_instances=1,
            )
            scheduler.add_job(
                purge_ai_message_log,
                "cron",
                id="purge_ai_message_log",
                name="AI 對話紀錄到期清除",
                hour=4,
                minute=20,
                second=0,
                jitter=300,
                misfire_grace_time=3600,
                max_instances=1,
            )
            scheduler.add_job(
                purge_ai_safety_event,
                "cron",
                id="purge_ai_safety_event",
                name="AI 可疑事件到期清除",
                hour=4,
                minute=25,
                second=0,
                jitter=300,
                misfire_grace_time=3600,
                max_instances=1,
            )
            self._add_job(
                (APIType.Google, 6),
                analyze_ai_topics,
                "interval",
                id="analyze_ai_topics",
                name="AI 話題分析",
                minutes=3,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=90,
            )
            scheduler.add_job(
                purge_ai_topic,
                "cron",
                id="purge_ai_topic",
                name="AI 話題分析到期清除",
                hour=4,
                minute=30,
                second=0,
                jitter=300,
                misfire_grace_time=3600,
                max_instances=1,
            )
            scheduler.add_job(
                settle_website_link_rate,
                "cron",
                id="settle_website_link_rate",
                name="析域帳號連結率結算",
                minute=5,
                second=0,
                jitter=60,
                misfire_grace_time=300,
                max_instances=1,
            )

            # 統計任務 - 保留 misfire_grace_time + max_instances
            scheduler.add_job(
                self.add_voice_time,
                "cron",
                id="add_voice_time",
                name="語音時數累計",
                minute="*/1",
                second=30,
                misfire_grace_time=20,
                max_instances=1,
            )

            for birthday in guild_features.birthdays():
                scheduler.add_job(
                    self.birthday_task,
                    "cron",
                    id=f"birthday_{birthday.guild_id}",
                    name="生日訊息",
                    args=[birthday.guild_id],
                    month=birthday.month,
                    day=birthday.day,
                    hour=birthday.hour,
                    minute=birthday.minute,
                    second=0,
                    misfire_grace_time=60,
                )
            if get_settings().USER_COUNT_RECORDING:
                scheduler.add_job(
                    record_users_count,
                    "cron",
                    id="record_users_count",
                    name="每日人數紀錄",
                    args=[self.bot],
                    hour=0,
                    minute=0,
                    second=0,
                    jitter=240,
                    max_instances=1,
                )
                # scheduler.add_job(self.new_years_eve_task, CronTrigger(month=1, day=1, hour=0, minute=0, second=0), misfire_grace_time=60)

        # 抽獎
        for giveaway in sclient.sqldb.get_active_giveaways():
            view = GiveawayView(giveaway, sqldb=sclient.sqldb, bot=self.bot)
            self.bot.add_view(view)
            view.schedule_end()
            log.debug("Loaded giveaway", extra={"giveaway_id": giveaway.id})

        if not scheduler.running:
            scheduler.start()

    async def earthquake_check(self):
        cache = sclient.sqldb.get_notify_cache(NotifyChannelType.MajorQuakeNotifications)
        timefrom = cache.value if cache else utils.nowtz() - timedelta(days=1)
        try:
            earthquake_records = cwa_api.get_earthquake_report_auto(timefrom.strftime("%Y-%m-%dT%H:%M:%S"), True)
        except APINetworkError as e:
            # 氣象署連線偶爾會逾時或被重置，等下一輪從快取時間點接著抓即可
            log.warning("earthquake_check network error: %s", e)
            return
        except Exception:
            log.exception("earthquake_check error")
            return

        if not earthquake_records:
            return

        for data in earthquake_records:
            if data.is_significant:
                await self.bot.send_notify_channel(
                    data.embed(), NotifyChannelType.MajorQuakeNotifications, "顯著有感地震報告"
                )
            else:
                await self.bot.send_notify_channel(
                    data.embed(), NotifyChannelType.SlightQuakeNotifications, "小區域地震報告"
                )

        timefrom = earthquake_records[-1].originTime + timedelta(seconds=1)
        sclient.sqldb.set_notify_cache(NotifyChannelType.MajorQuakeNotifications, timefrom)

    async def weather_check(self):
        weathers = cwa_api.get_weather_data()
        if not weathers:
            return
        weather = weathers[0]
        text = f"現在天氣： {weather.WeatherElement.Weather if weather.WeatherElement.Weather != '-99' else '--'}/{weather.WeatherElement.AirTemperature}°C"
        if weather.WeatherElement.AirTemperature == weather.WeatherElement.DailyExtreme.DailyHigh.AirTemperature:
            text += " （最高溫）"
        elif weather.WeatherElement.AirTemperature == weather.WeatherElement.DailyExtreme.DailyLow.AirTemperature:
            text += " （最低溫）"
        await self.bot.change_presence(activity=discord.CustomActivity(name=text))

    async def weather_warning_check(self):
        apidatas = cwa_api.get_weather_warning()
        if not apidatas:
            return

        cache = sclient.sqldb.get_notify_cache(NotifyChannelType.WeatherWarning)
        report_time = cache.value if cache else utils.nowtz() - timedelta(days=1)
        datas = [i for i in apidatas if i.datasetInfo.issueTime > report_time]
        for data in datas:
            report_time = data.datasetInfo.issueTime
            await self.bot.send_notify_channel(data.embed(), NotifyChannelType.WeatherWarning)
        sclient.sqldb.set_notify_cache(NotifyChannelType.WeatherWarning, report_time)

    async def typhoon_warning_check(self):
        cache = sclient.sqldb.get_notify_cache(NotifyChannelType.TyphoonWarning)
        report_time = cache.value if cache else utils.nowtz() - timedelta(days=1)

        apidatas = ncdr_rss.get_typhoon_warning(after=report_time)
        log.info("typhoon_warning_check", extra={"found": len(apidatas), "after": report_time})
        if not apidatas:
            return

        datas = [i for i in apidatas if i.updated > report_time]
        for data in datas:
            report_time = data.updated
            await self.bot.send_notify_channel(data.embed(), NotifyChannelType.TyphoonWarning)
        sclient.sqldb.set_notify_cache(NotifyChannelType.TyphoonWarning, report_time)

    async def forecast_update(self):
        forecast = cwa_api.get_forecast()
        if forecast and forecast.forecast_all:
            await self.bot.edit_notify_channel(forecast.embed(), NotifyChannelType.WeatherForecast, "6小時天氣預報")

    async def apex_map_rotation(self):
        try:
            data = apexapi.get_map_rotation()
            if data:
                await self.bot.edit_notify_channel(data.embeds(), NotifyChannelType.ApexRotation)
        except APINetworkError as e:
            if e.status_code == 429:
                log.warning("apex_map_rotation rate limited")
            else:
                log.exception("apex_map_rotation error")
        except ValidationError as e:
            log.warning("apex_map_rotation 回應格式不符", extra={"error": str(e)})

    async def twitch_live(self):
        log.debug("twitch_live start")
        caches = sclient.sqldb.get_community_caches(NotifyCommunityType.TwitchLive)
        if not caches:
            return

        users_id = [user_id for user_id in caches.keys()]
        # 下播時間取查詢之前的時間：查詢到清除之間才開台的紀錄，開台時間會晚於它，不會被誤清
        checked_at = utils.nowtz()
        data = tw_api.get_lives(users_id)
        log.debug("twitch_live data", extra={"data": data})

        for user_id in users_id:
            live_data = data[user_id]
            if live_data:
                # 直播中：與 Twitch bot 的開台事件搶佔，搶到的才發；超過一天的開台照樣寫入紀錄但不發
                claimed = sclient.sqldb.claim_twitch_live(user_id, live_data.started_at)
                if claimed and not _is_older_than_one_day(live_data.started_at):
                    embed = live_data.embed()
                    await self.bot.send_notify_communities(embed, NotifyCommunityType.TwitchLive, user_id)
            elif caches[user_id]:
                # 直播結束
                sclient.sqldb.clear_twitch_live(user_id, checked_at)

    async def twitch_video(self):
        caches = sclient.sqldb.get_community_caches(NotifyCommunityType.TwitchVideo)
        if not caches:
            return

        update_data: dict[str, datetime] = {}
        for user_id, cache in caches.items():
            videos = tw_api.get_videos(user_id, after=cache.value)

            if videos:
                videos.reverse()
                update_data[user_id] = videos[-1].created_at

                for video in videos:
                    if _is_older_than_one_day(video.created_at):
                        continue
                    embed = video.embed()
                    await self.bot.send_notify_communities(embed, NotifyCommunityType.TwitchVideo, video.user_id)

        sclient.sqldb.set_community_caches(NotifyCommunityType.TwitchVideo, update_data)

    async def twitch_clip(self):
        caches = sclient.sqldb.get_community_caches(NotifyCommunityType.TwitchClip)
        if not caches:
            return

        update_data: dict[str, datetime | None] = {}
        for user_id, cache in caches.items():
            clips = tw_api.get_clips(user_id, started_at=cache.value)
            if clips:
                newest = clips[0].created_at
                broadcaster_id = clips[0].broadcaster_id

                # 取得剪輯的來源影片（直播）
                video_ids = [clip.video_id for clip in clips if clip.video_id]
                videos_dict: dict[str, object] = {}
                if video_ids:
                    api_video = tw_api.get_videos(video_ids=list(set(video_ids)))
                    videos_dict = {video.id: video for video in api_video} if api_video else {}

                for clip in clips:
                    newest = clip.created_at if clip.created_at > newest else newest
                    if not clip.video_id:
                        continue
                    video = videos_dict.get(clip.video_id)
                    if not video:
                        continue
                    if clip.title != video.title:
                        if _is_older_than_one_day(clip.created_at):
                            continue
                        embed = clip.embed(video)
                        await self.bot.send_notify_communities(embed, NotifyCommunityType.TwitchClip, broadcaster_id)

                update_data[broadcaster_id] = newest + timedelta(seconds=1)

        sclient.sqldb.set_community_caches(NotifyCommunityType.TwitchClip, update_data)

    async def youtube_video(self):
        caches = sclient.sqldb.get_community_caches(NotifyCommunityType.Youtube)
        if not caches:
            return

        for ytchannel_id, cache in caches.items():
            # 抓取資料
            rss_data = yt_rss.get_videos(ytchannel_id, cache.value if cache else None)
            if not rss_data:
                continue

            # 由舊到新處理
            rss_data.reverse()
            api_videos = google_api.get_video([d.yt_videoid for d in rss_data]) or []
            videos_dict = {video.id: video for video in api_videos}

            for rss_video in rss_data:
                video = videos_dict.get(rss_video.yt_videoid)
                if not video:
                    continue
                # 原子地搶佔快取，web 推播已通知過的影片會在這裡被略過
                if not sclient.sqldb.claim_community_cache(
                    NotifyCommunityType.Youtube, ytchannel_id, rss_video.uplood_at
                ):
                    continue
                log.info("youtube_video: RSS 補抓到新影片 %s", video.id)

                if not _is_older_than_one_day(video.snippet.publishedAt):
                    embed = video.embed()
                    await self.bot.send_notify_communities(
                        embed, NotifyCommunityType.Youtube, ytchannel_id, no_mention=video.is_live_end
                    )

                if video.is_live_upcoming_with_time:
                    assert video.liveStreamingDetails.scheduledStartTime is not None, (
                        "Scheduled start time should not be None for upcoming live videos"
                    )
                    self._add_job(
                        (APIType.Google, 1),
                        youtube_start_live_notify,
                        DateTrigger(video.liveStreamingDetails.scheduledStartTime + timedelta(seconds=30)),
                        args=[self.bot, video],
                    )

    async def notify_twitter_tweet_updates(self):
        log.debug("notify_twitter_tweet_updates start")
        caches = sclient.sqldb.get_community_caches(NotifyCommunityType.TwitterTweet)
        if not caches:
            return

        update_data: dict[str, datetime] = {}
        for twitter_user_id, cache in caches.items():
            try:
                log.debug("notify_twitter_tweet_updates", extra={"twitter_user_id": twitter_user_id})
                # tweets = rss_hub.get_twitter(user_name, local=True, after=cache.value)
                results = cli_api.get_user_timeline(twitter_user_id, after=cache.value)

                log.debug("notify_twitter_tweet_updates data", extra={"results": results})

                if results is None:
                    log.warning(
                        "notify_twitter_tweet_updates error / not found", extra={"twitter_user_id": twitter_user_id}
                    )
                    # sclient.sqldb.remove_notify_community(NotifyCommunityType.TwitterTweet, twitter_user_id)
                elif results.list:
                    tweets = results.list
                    tweets.reverse()
                    newest = tweets[0].createdAt
                    for tweet in tweets:
                        newest = tweet.createdAt if tweet.createdAt > newest else newest
                        # await self.bot.send_notify_communities(None, NotifyCommunityType.TwitterTweet, user_name, content=f"{tweet.author} 轉推了推文↩️\n{tweet.link}" if tweet.is_retweet else f"{tweet.author} 發布新推文\n{tweet.link}")
                        if not _is_older_than_one_day(tweet.createdAt):
                            await self.bot.send_notify_communities(
                                None,
                                NotifyCommunityType.TwitterTweet,
                                twitter_user_id,
                                default_content=f"{tweet.tweetBy.fullName} 轉推了推文↩️"
                                if tweet.is_retweet
                                else f"{tweet.tweetBy.fullName} 發布新推文",
                                additional_content=tweet.url,
                            )

                    update_data[twitter_user_id] = newest + timedelta(seconds=1)
                await asyncio.sleep(1)
            except subprocess.CalledProcessError as e:
                log.error(
                    "notify_twitter_tweet_updates rettiwt failed",
                    extra={"twitter_user_id": twitter_user_id, "returncode": e.returncode, "stderr": e.stderr},
                )
                continue
            except Exception as e:
                log.error(
                    "notify_twitter_tweet_updates error",
                    extra={"twitter_user_id": twitter_user_id, "error": str(e)},
                    exc_info=e,
                )
                continue

        sclient.sqldb.set_community_caches(NotifyCommunityType.TwitterTweet, update_data)

    async def add_voice_time(self):
        log.debug("add_voice_time start")
        voice_time_counter = sqldb.cache.voice_time_counter.raw()
        if not voice_time_counter:
            log.debug("Voice time counter cache is empty")
            return
        for guild_id in voice_time_counter:
            guild = self.bot.get_guild(guild_id)
            if not guild:
                log.warning("Guild not found for voice time counting", extra={"guild_id": guild_id})
                continue
            if voice_times.get(guild_id) is None:
                voice_times[guild_id] = {}

            for channel in guild.voice_channels:
                if channel == guild.afk_channel:
                    continue
                for member in channel.members:
                    if not member.voice.deaf and not member.voice.mute:
                        if voice_times[guild_id].get(member.id) is None:
                            voice_times[guild_id][member.id] = timedelta(minutes=1)
                        else:
                            voice_times[guild_id][member.id] += timedelta(minutes=1)

    async def save_voice_time(self):
        # 2025-10-26
        log.debug("save_voice_time start")
        if not voice_times:
            return
        records_to_update: list[VoiceTime] = []
        for guild_id, user_times in voice_times.items():
            discord_ids = list(user_times.keys())
            db_records = sclient.sqldb.get_voice_times(discord_ids, guild_id)

            for discord_id, delta in user_times.items():
                if discord_id not in db_records:
                    db_records[discord_id] = VoiceTime(discord_id=discord_id, guild_id=guild_id, total_minute=delta)
                else:
                    db_records[discord_id].total_minute += delta

            records_to_update.extend(db_records.values())

        sqldb.batch_merge(records_to_update)
        voice_times.clear()

    async def birthday_task(self, guild_id: int):
        birthday = next((b for b in guild_features.birthdays() if b.guild_id == guild_id), None)
        if birthday is None:
            log.warning("生日設定列不存在", extra={"guild_id": guild_id})
            return
        channel = self.bot.get_channel(birthday.channel_id)
        if channel is None:
            log.warning("生日訊息頻道不存在", extra={"guild_id": guild_id, "channel_id": birthday.channel_id})
            return
        await channel.send(birthday.message)  # type: ignore[union-attr]

    async def new_years_eve_task(self):
        channel = self.bot.get_channel(643764975663448064)
        assert channel, "Channel not found"
        msg = await channel.send(
            "新的一年 祝大家新年快樂~🎉\n來自快樂營的2025新年轟炸 @everyone ",
            allowed_mentions=discord.AllowedMentions(everyone=True),
        )
        await msg.add_reaction("🎉")


async def refresh_yt_push():
    config = sqldb.get_websub_config(APIType.Google, 4)
    assert config.callback_uri, "Callback URL is not set"
    # TODO: 改用 WebSubInstance統一處理
    for record in sclient.sqldb.get_expiring_push_records():
        # TODO: 需要處理 secret
        if not yt_push.add_push(record.channel_id, config.callback_uri, config.hub_secret):
            continue
        await asyncio.sleep(3)
        try:
            data = yt_push.get_push(record.channel_id, config.callback_uri, config.hub_secret)
        except APINetworkError:
            log.warning("refresh_yt_push: 查詢訂閱狀態失敗", extra={"channel_id": record.channel_id}, exc_info=True)
            continue

        if data and data.has_verify:
            record.push_at = data.last_successful_verification
            record.expire_at = data.expiration_time
            sclient.sqldb.merge(record)
            log.info("refresh_yt_push: %s 已更新到期為 %s", record.channel_id, record.expire_at)
            await asyncio.sleep(1)
        else:
            log.warning("refresh_yt_push failed", extra={"channel_id": record.channel_id})


async def youtube_start_live_notify(bot: DiscordBot, video: YoutubeVideo):
    log.info("youtube_start_live_notify", extra={"title": video.snippet.title})
    if _is_older_than_one_day(video.snippet.publishedAt):
        return
    for _ in range(30):
        video_now = google_api.get_video(video.id)[0]
        if video_now.snippet.liveBroadcastContent == "live":
            log.info("youtube_start_live_notify is live", extra={"title": video_now.snippet.title})

            embed = video_now.embed()
            await bot.send_notify_communities(embed, NotifyCommunityType.Youtube, video_now.snippet.channelId)
            break
        await asyncio.sleep(120)


async def refresh_ip_last_seen_arp():
    """定時更新IP最後出現時間 (使用ARP)"""
    log.debug("refresh_ip_last_seen start")
    now = utils.nowtz()
    arp_list = utils.get_arp_list()
    details_list = [UserIPDetails(ip=ip, mac=mac, last_seen=now) for ip, mac in arp_list]
    sqldb.batch_merge(details_list)


def _nmap_scan_up_hosts(ips_string: str) -> list[str]:
    """以 nmap 掃描主機並回傳在線的主機（同步阻塞，需在 thread 中執行）"""
    nm = nmap.PortScanner()
    nm.scan(hosts=ips_string, arguments="-sn --min-parallelism 3")

    if ips_string and not nm.all_hosts():
        # ARP scan 在無 root/Npcap 權限時可能掃不到任何主機，改用 ICMP echo 重試
        log.warning("refresh_ip_last_seen_nmap: ARP scan 未偵測到任何主機，改用 ICMP echo 重試")
        nm.scan(hosts=ips_string, arguments="-sn -PE --min-parallelism 3")

    return [host for host in nm.all_hosts() if nm[host].state() == "up"]


async def refresh_ip_last_seen_nmap():
    """定時更新IP最後出現時間 (使用Nmap)"""
    log.debug("refresh_ip_last_seen_nmap start")
    now = utils.nowtz()
    ips = sqldb.get_active_ips(
        utils.nowtz().replace(year=2025, month=8, day=11, hour=0, minute=0, second=0)
    )  # 現在設定指定時間，之後再改成動態計算過去30天
    ips_string = " ".join([str(target.ip) for target in ips])

    try:
        up_hosts = await asyncio.to_thread(_nmap_scan_up_hosts, ips_string)
    except nmap.PortScannerError as e:
        # 關機時 systemd 會對整個 cgroup 送 SIGTERM，nmap 被中斷後只輸出半份 XML；下一輪重掃即可
        log.warning("refresh_ip_last_seen_nmap: nmap 掃描中斷或輸出不完整: %s", str(e)[:200])
        return
    active_ips = [UserIPDetails(ip=host, last_seen=now) for host in up_hosts]

    sqldb.batch_merge(active_ips)


async def record_users_count(bot: DiscordBot):
    """定時記錄用戶數量；只採用成員快取完整載入時的取樣，全部不完整就不寫入"""
    log.debug("record_users_count start")
    users_count = 0
    servers_count = 0
    for i in range(5):
        if i:
            await asyncio.sleep(120)
        if bot.is_ready() and all(g.chunked for g in bot.guilds):
            users_count = max(users_count, len(bot.users))
            servers_count = max(servers_count, len(bot.guilds))
    if not users_count:
        log.warning("record_users_count skipped: member cache not fully loaded")
        return
    shard_id = bot.shard_id
    record = UsersCountRecord(
        record_date=utils.nowtz().date(), users_count=users_count, servers_count=servers_count, shard_id=shard_id
    )
    sqldb.add(record)


async def refresh_db_cache():
    sqldb.refresh_voice_time_counter_cache()


def setup(bot):
    bot.add_cog(task(bot))
