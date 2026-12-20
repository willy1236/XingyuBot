"""
此處提供bot在初始化與執行時所需的設定與物件（如api等）
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import tweepy

from .database import APIType, sqldb
from .providers import *
from .runtime import lazy
from .settings import get_settings

if TYPE_CHECKING:
    from .database.postgresql.client import SQLRepository

log = logging.getLogger(__name__)


__all__ = [
    "mcss_api",
    "mcsm_api",
    "yt_rss",
    "google_api",
    "yt_push",
    "tw_api",
    "rss_hub",
    "cwa_api",
    "apexapi",
    "cli_api",
    "ncdr_rss",
    "drive_share_guilds",
    "mcserver_guilds",
    "jail_guilds",
    "happycamp_guild",
    "main_guild_id",
    "debug_guilds",
    "debug_mode",
    "task_report",
    "feedback_channel",
    "error_report",
    "report_channel",
    "dm_channel",
    "mentioned_channel",
    "mention_everyone_channel",
    "vip_admin_channel",
]

# api
mcss_api = lazy("mcss_api", McssAPI)
mcsm_api = lazy("mcsm_api", McsManagerAPI)
yt_rss = lazy("yt_rss", YoutubeRSS)
google_api = lazy("google_api", GoogleAPI)
yt_push = lazy("yt_push", YoutubePush)
tw_api = lazy("tw_api", TwitchAPI)
twitter_api = lazy("twitter_api", lambda: tweepy.Client(sqldb.get_access_token(APIType.Twitter).access_token))
rss_hub = lazy("rss_hub", RssHub)
cwa_api = lazy("cwa_api", CWA_API)
apexapi = lazy("apexapi", ApexAPI)
cli_api = lazy("cli_api", CLIInterface)
ncdr_rss = lazy("ncdr_rss", NCDRRSS)
riot_api = lazy("riot_api", RiotAPI)

settings = get_settings()

# 以下三份在 import 時是空的，runtime.init() 就地填入；指令的 guild_ids 持有同一個 list 物件
drive_share_guilds: list[int] = []
mcserver_guilds: list[int] = []
#: 有懲戒集中營設定的伺服器；由 `guild_features.load` 就地填入，不放進 `load_database_lists`（只應有一個來源）
jail_guilds: list[int] = []
#: 戶籍：guild_id -> role_id
guild_registration: dict[int, int] = {}


def load_database_lists(db: SQLRepository) -> None:
    drive_share_guilds[:] = db.get_enable_drive_share_guilds()
    mcserver_guilds[:] = db.get_enable_mcserver_guilds()
    guild_registration.clear()
    guild_registration.update(db.get_raw_registrations())


def main_guild_id() -> int | None:
    """主伺服器（`HAPPYCAMP_GUILD` 的第一個）；沒有設定時為 None。"""
    guilds = get_settings().HAPPYCAMP_GUILD
    return guilds[0] if guilds else None


# runtime settings
happycamp_guild: list[int] = settings.HAPPYCAMP_GUILD
debug_guilds: list[int] = settings.DEBUG_GUILDS
debug_mode: bool = settings.DEBUG_MODE
task_report: int = settings.TASK_REPORT
feedback_channel: int = settings.FEEDBACK_CHANNEL
error_report: int = settings.ERROR_REPORT
report_channel: int = settings.REPORT_CHANNEL
dm_channel: int = settings.DM_CHANNEL
mentioned_channel: int = settings.MENTIONED_CHANNEL
mention_everyone_channel: int = settings.MENTION_EVERYONE_CHANNEL
vip_admin_channel: int = settings.VIP_ADMIN_CHANNEL
