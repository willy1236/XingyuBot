from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar
from uuid import UUID

import discord
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Interval,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, CIDR, JSONB, MACADDR, TIMESTAMP
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import mapped_column, relationship
from sqlmodel import Field, Relationship, text

from starlib.base import ListObject
from starlib.fileDatabase import Jsondb
from starlib.utils import BotEmbed, nowtz

from .enums import *
from .schemas import *


class DiscordIdentity(UsersSchema, table=True):
    """Discord 帳號對應的使用者 ID 快取；權威來源是 auth server，查無此人時存的是 bot 發的臨時 ID"""

    __tablename__ = "discord_identity"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    # 一位域民可以有多個 Discord 帳號，不設唯一
    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), index=True, nullable=False))
    is_formal: bool = Field(sa_column=Column(Boolean, nullable=False))
    # 域民代號，臨時 ID 為空
    username: str | None = Field(sa_column=Column(String))
    roles: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(String), nullable=False, server_default="{}"))
    suspended: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default="false"))
    # 最後一次從 auth server 得到明確答案（200 或 404）的時間
    checked_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class LinkedAccount(UsersSchema, table=True):
    """舊的外部平台帳號綁定，一個平台一人一筆。已無寫入點：Twitch、Minecraft 改由 auth server 管理，Google 綁定已廢除"""

    __tablename__ = "linked_account"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), index=True, nullable=False))
    platform: PlatformType = Field(sa_column=Column(SmallInteger, index=True, nullable=False))
    external_id: str = Field(sa_column=Column(String, index=True, nullable=False))
    display_name: str | None = Field(sa_column=Column(String))
    platform_data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="unique_linked_platform_account"),
        UniqueConstraint("user_id", "platform", name="unique_linked_user_platform"),
        {**UsersSchema.__table_args__},
    )


class DriveShare(UsersSchema, table=True):
    """「94共用啦」雲端資料夾的共用設定，一人一筆"""

    __tablename__ = "drive_share"

    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), primary_key=True))
    gmail: str = Field(sa_column=Column(String, nullable=False))
    share_id: str = Field(sa_column=Column(String, nullable=False))


#: 公開頁可勾選的區塊，順序即顯示順序
PUBLIC_PROFILE_SECTIONS = ("points", "pets", "voice", "participation", "playlists", "discord_names")


class PublicProfile(UsersSchema, table=True):
    """域民公開頁的設定，一人一筆；沒有紀錄等同未開啟"""

    __tablename__ = "public_profile"

    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), primary_key=True))
    enabled: bool = Field(sa_column=Column(Boolean, nullable=False, server_default=text("false")), default=False)
    sections: list[str] = Field(
        sa_column=Column(ARRAY(String), nullable=False, server_default=text("'{}'")), default_factory=list
    )


class NetBirdBinding(UsersSchema, table=True):
    __tablename__ = "netbird_binding"

    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), primary_key=True))
    group_id: str = Field(sa_column=Column(String))
    group_name: str | None = Field(sa_column=Column(String))
    last_setup_key_id: str | None = Field(sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)), default_factory=lambda: nowtz())
    updated_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0)))


# 歌單名稱長度上限；merge_user_data 撞名改名時也要遵守
MAX_PLAYLIST_NAME_LENGTH = 50


class MusicPlaylist(UsersSchema, table=True):
    """使用者的個人歌單，綁使用者 ID（域民的 account_id 或臨時 ID），同一位域民的多個 Discord 帳號共用"""

    __tablename__ = "music_playlist"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    user_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), index=True, nullable=False))
    name: str = Field(sa_column=Column(String, nullable=False))
    created_at: datetime = Field(
        sa_column=Column(TIMESTAMP(True, 0), server_default=text("now()")), default_factory=lambda: nowtz()
    )
    #: 歌單、歌曲或來源每次寫入時加一，網頁以它偵測衝突
    version: int = Field(sa_column=Column(Integer, nullable=False, server_default=text("0")), default=0)

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="unique_user_playlist_name"),
        {**UsersSchema.__table_args__},
    )


class MusicPlaylistSource(UsersSchema, table=True):
    """歌單匯入過的外部歌單，/playlist sync 時依此重新擷取"""

    __tablename__ = "music_playlist_source"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    playlist_id: int = Field(
        sa_column=Column(Integer, ForeignKey("users.music_playlist.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    url: str = Field(sa_column=Column(String, nullable=False))
    title: str | None = Field(sa_column=Column(String))
    synced_at: datetime = Field(
        sa_column=Column(TIMESTAMP(True, 0), server_default=text("now()")), default_factory=lambda: nowtz()
    )

    __table_args__ = (
        UniqueConstraint("playlist_id", "url", name="unique_playlist_source_url"),
        {**UsersSchema.__table_args__},
    )


class MusicPlaylistSong(UsersSchema, table=True):
    __tablename__ = "music_playlist_song"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    playlist_id: int = Field(
        sa_column=Column(Integer, ForeignKey("users.music_playlist.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    # 來自外部歌單的歌曲；手動加入的單曲為 None
    source_id: int | None = Field(
        sa_column=Column(Integer, ForeignKey("users.music_playlist_source.id", ondelete="SET NULL"), index=True)
    )
    position: int = Field(sa_column=Column(Integer, nullable=False))
    url: str = Field(sa_column=Column(String, nullable=False))
    title: str = Field(sa_column=Column(String, nullable=False))
    duration: int | None = Field(sa_column=Column(Integer))


class DiscordUser(DiscordUsersSchema, table=True):
    __tablename__ = "user_discord"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    max_sign_consecutive_days: int | None = Field(sa_column=Column(Integer))
    meatball_times: int | None = Field(sa_column=Column(Integer))
    guaranteed: int | None = Field(sa_column=Column(Integer))
    registrations_id: int | None = Field(
        sa_column=Column(Integer, ForeignKey("stardb_idbase.discord_registrations.registrations_id"), default=None)
    )

    registration: DiscordRegistration = Relationship(back_populates="members")


class UserPoint(DiscordUsersSchema, table=True):
    __tablename__ = "user_point"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    stardust: int = Field(sa_column=Column(Integer), default=0)
    point: int = Field(sa_column=Column(Integer), default=0)
    rcoin: int = Field(sa_column=Column(Integer), default=0)


class UserBet(DiscordUsersSchema, table=True):
    __tablename__ = "user_bet"

    bet_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    bet_option: int = Field(sa_column=Column(SmallInteger))
    bet_amount: int = Field(sa_column=Column(Integer))
    bet_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class UserPoll(DiscordUsersSchema, table=True):
    __tablename__ = "user_poll"

    poll_id: int = Field(sa_column=Column(Integer, primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    vote_option: int = Field(sa_column=Column(Integer, primary_key=True))
    vote_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    vote_magnification: int = Field(sa_column=Column(Integer), default=1)


class UserAccount(DiscordUsersSchema, table=True):
    __tablename__ = "user_account"

    main_account: int = Field(sa_column=Column(BigInteger, primary_key=True))
    alternate_account: int = Field(sa_column=Column(BigInteger, primary_key=True))


class UserParty(DiscordUsersSchema, table=True):
    __tablename__ = "user_party"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    party_id: int = Field(sa_column=Column(Integer, ForeignKey("stardb_idbase.party_datas.party_id"), primary_key=True))

    party: Party = Relationship(back_populates="members")


class UserModerate(DiscordUsersSchema, table=True):
    __tablename__ = "user_moderate"

    warning_id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger))
    moderate_type: WarningType = Field(sa_column=Column(Integer))
    moderate_user: int = Field(sa_column=Column(BigInteger))
    create_guild: int = Field(sa_column=Column(BigInteger))
    create_time: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    reason: str | None = Field(sa_column=Column(String))
    last_time: timedelta | None = Field(sa_column=Column(Interval))
    guild_only: bool | None = Field(sa_column=Column(Boolean))
    officially_given: bool | None = Field(sa_column=Column(Boolean))

    def embed(self, bot: discord.Bot) -> discord.Embed:
        user = bot.get_user(self.discord_id)
        moderate_user = bot.get_user(self.moderate_user)
        guild = bot.get_guild(self.create_guild)

        name = f"{user.name if user else f'<@{self.discord_id}>'} 的警告單"
        description = f"**編號：{self.warning_id}（{Jsondb.get_tw(self.moderate_type, 'warning_type')}）**\n- 被警告用戶：{user.mention if user else f'<@{self.discord_id}>'}\n- 管理員：{guild.name if guild else self.create_guild}/{moderate_user.mention if moderate_user else f'<@{self.moderate_user}>'}\n- 原因：{self.reason}\n- 時間：{self.create_time.strftime('%Y-%m-%d %H:%M:%S')}"
        if self.last_time:
            description += f"\n- 禁言時長：{self.last_time}"
        if self.officially_given:
            description += "\n- 官方認證警告"
        if self.guild_only:
            description += "\n- 伺服器內警告"
        embed = BotEmbed.general(
            name=name,
            icon_url=user.display_avatar.url if user else None,
            description=description,
        )
        return embed

    def display_embed_field(self, bot: discord.Bot) -> tuple[str, str]:
        moderate_user = bot.get_user(self.moderate_user)
        guild = bot.get_guild(self.create_guild)
        name = f"編號：{self.warning_id}（{Jsondb.get_tw(self.moderate_type, 'warning_type')}）"
        value = f"{guild.name if guild else self.create_guild}/{moderate_user.mention if moderate_user else f'<@{self.moderate_user}>'}\n{self.reason}\n{self.create_time.strftime('%Y-%m-%d %H:%M:%S')}"
        if self.officially_given and self.guild_only:
            value += "\n官方認證警告 & 伺服器內警告"
        elif self.officially_given:
            value += "\n官方認證警告"
        elif self.guild_only:
            value += "\n伺服器內警告"

        return name, value


class RoleSave(DiscordUsersSchema, table=True):
    __tablename__ = "role_save"

    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    role_name: str = Field(sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class RoleSaveMember(DiscordUsersSchema, table=True):
    __tablename__ = "role_save_member"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True))


class Pet(DiscordUsersSchema, table=True):
    __tablename__ = "user_pet"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    pet_species: str = Field(sa_column=Column(String))
    pet_name: str = Field(sa_column=Column(String))
    food: int | None = Field(sa_column=Column(Integer))


class TwitchPoint(DiscordUsersSchema, table=True):
    __tablename__ = "twitch_point"

    twitch_id: int = Field(sa_column=Column(Integer, primary_key=True))
    broadcaster_id: int = Field(sa_column=Column(Integer, primary_key=True))
    point: int = Field(default=0)


class HappycampVIP(HappycampSchema, table=True):
    __tablename__ = "vip_info"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    vip_level: int = Field(sa_column=Column(Integer))
    vip_admin: bool = Field(default=False)
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    updated_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class HappycampVIPChannel(HappycampSchema, table=True):
    __tablename__ = "vip_channel"

    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    vip_level: int = Field(sa_column=Column(Integer, primary_key=True))


class HappycampQuizRecord(HappycampSchema, table=True):
    __tablename__ = "quiz_record"

    record_id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger))
    quiz_id: int = Field(sa_column=Column(Integer))
    score: int = Field(sa_column=Column(Integer))
    taken_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class HappycampApplicationForm(HappycampSchema, table=True):
    __tablename__ = "application_form"

    form_id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger))
    content: str = Field(sa_column=Column(Text))
    status: int = Field(sa_column=Column(SmallInteger), default=0)  # 0: pending, 1: approved, 2: rejected
    submitted_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    reviewed_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=True))
    reviewer_id: int | None = Field(sa_column=Column(BigInteger, nullable=True))
    review_comment: str | None = Field(sa_column=Column(Text, nullable=True))
    change_vip_level: int | None = Field(sa_column=Column(Integer, nullable=True))

    def embed(self):
        user_mention = f"<@{self.discord_id}>"
        status_dict = {0: "待審核", 1: "已通過", 2: "已拒絕"}
        embed = BotEmbed.general(
            name=f"申請表單 #{self.form_id} - {status_dict.get(self.status, '未知狀態')}",
            description=f"- 申請人：{user_mention}\n- 提交時間：{self.submitted_at.strftime('%Y-%m-%d %H:%M:%S')}\n- 審核時間：{self.reviewed_at.strftime('%Y-%m-%d %H:%M:%S') if self.reviewed_at else '尚未審核'}\n- 審核者：{f'<@{self.reviewer_id}>' if self.reviewer_id else '尚未審核'}\n- 審核意見：{self.review_comment if self.review_comment else '無'}",
            icon_url=None,
        )
        embed.add_field(name="申請內容", value=self.content or "無")
        embed.add_field(
            name="變更 VIP 等級", value=str(self.change_vip_level) if self.change_vip_level is not None else "無"
        )
        return embed


class Community(BasicSchema, table=True):
    __tablename__ = "community_info"

    id: str = Field(primary_key=True)
    type: PlatformType = Field(sa_column=Column(Integer, primary_key=True))
    username: str
    display_name: str | None


class WebsiteWeeklyActivity(BasicSchema, table=True):
    """網站每週有使用的 Discord，以及當週是否連結析域帳號（null 表示當時查不到）"""

    __tablename__ = "website_weekly_activity"

    week_start: date = Field(sa_column=Column(Date, primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    linked: bool | None = Field(sa_column=Column(Boolean, nullable=True))


class WebsiteLinkClick(BasicSchema, table=True):
    """網站個人區「連結析域帳號」入口每週被按下的次數"""

    __tablename__ = "website_link_click"

    week_start: date = Field(sa_column=Column(Date, primary_key=True))
    count: int = Field(sa_column=Column(Integer, nullable=False, server_default=text("0")), default=0)


class NotifyChannel(BasicSchema, table=True):
    __tablename__ = "notify_channel"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    notify_type: NotifyChannelType = Field(sa_column=Column(Integer, primary_key=True))
    channel_id: int = Field(sa_column=Column(BigInteger))
    role_id: int | None = Field(sa_column=Column(BigInteger))
    message: str | None


class NotifyCommunity(BasicSchema, table=True):
    __tablename__ = "notify_community"

    notify_type: NotifyCommunityType = Field(sa_column=Column(Integer, primary_key=True))
    community_id: str = Field(primary_key=True)
    community_type: PlatformType = Field(sa_column=Column(Integer, primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    channel_id: int = Field(sa_column=Column(BigInteger))
    role_id: int | None = Field(sa_column=Column(BigInteger))
    message: str | None


class DynamicVoiceLobby(BasicSchema, table=True):
    __tablename__ = "dynamic_voice_lobby"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    channel_id: int = Field(sa_column=Column(BigInteger))
    default_room_name: str | None = Field(sa_column=Column(String(255), nullable=True))


class DynamicVoice(BasicSchema, table=True):
    __tablename__ = "dynamic_channel"

    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    creator_id: int = Field(sa_column=Column(BigInteger))
    guild_id: int = Field(sa_column=Column(BigInteger))
    password: str | None = Field(sa_column=Column(String(255), nullable=True))


class Bet(BasicSchema, table=True):
    __tablename__ = "bet_data"

    bet_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    title: str
    blue_title: str
    pink_title: str
    is_on: bool
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class Poll(BasicSchema, table=True):
    __tablename__ = "poll_data"

    poll_id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    title: str
    creator_id: int = Field(sa_column=Column(BigInteger))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    guild_id: int = Field(sa_column=Column(BigInteger))
    message_id: int | None = Field(sa_column=Column(BigInteger))
    end_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=True))
    number_of_user_votes: int | None
    ban_alternate_account_voting: bool | None
    show_name: bool | None
    check_results_in_advance: bool | None
    results_only_initiator: bool | None
    can_change_vote: bool | None  # not implemented yet
    #: 投票訊息所在頻道；舊投票為 None（頻道未知，message_id 也不是訊息 ID）
    channel_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    #: 截止時間（V-04 起寫入）
    deadline: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0), nullable=True))
    #: 結算時訊息沒能更新的原因代碼，沒問題時為 None
    message_failure: str | None = Field(default=None)


class PollOption(BasicSchema, table=True):
    __tablename__ = "poll_options"

    poll_id: int = Field(primary_key=True)
    option_id: int = Field(primary_key=True)
    option_name: str


class PollRole(BasicSchema, table=True):
    __tablename__ = "poll_role"

    poll_id: int = Field(primary_key=True)
    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    is_only_role: bool
    role_magnification: int


class TwitchBotJoinChannel(BasicSchema, table=True):
    __tablename__ = "twitch_bot_join_channel"

    twitch_id: int = Field(primary_key=True)
    action_channel_id: int | None = Field(sa_column=Column(BigInteger))
    point_name: str | None = Field(sa_column=Column(String(255)))
    #: inactive（登入過還沒啟用）、enabled、disabled
    state: str = Field(default="inactive", sa_column=Column(String, nullable=False, server_default=text("'inactive'")))
    #: 登入與啟用時更新，給營運入口顯示用
    login: str | None = Field(default=None, sa_column=Column(String))
    display_name: str | None = Field(default=None, sa_column=Column(String))
    avatar_url: str | None = Field(default=None, sa_column=Column(String))
    first_seen_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))
    #: 事件轉發的 Discord 伺服器，供顯示與權限檢查（W-11）
    action_guild_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    #: 營運入口停權的時間；不為 null 就是已停權（W-12）。刪除資料時不清除
    banned_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))
    banned_reason: str | None = Field(default=None, sa_column=Column(String))
    #: 實況主是否開放頻道的 mod 協作（進入頻道後台、聊天室管理指令）；既有頻道靠 server default 視為開啟
    mod_collab_enabled: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=text("true"))
    )


class TwitchChatCommand(BasicSchema, table=True):
    __tablename__ = "twitch_chat_command"

    twitch_id: int = Field(primary_key=True)
    name: str = Field(primary_key=True)
    response: str = Field(nullable=False)
    aliases: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String), nullable=False, server_default=text("'{}'"))
    )
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("true")))
    #: 全體冷卻秒數；既有指令的預設 30 等同舊行為
    global_cooldown: int = Field(default=30, sa_column=Column(Integer, nullable=False, server_default=text("30")))
    user_cooldown: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    #: everyone < subscriber < regular < vip < mod < broadcaster
    permission: str = Field(
        default="everyone", sa_column=Column(String, nullable=False, server_default=text("'everyone'"))
    )
    use_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    updated_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )
    builtin_conflict: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True), nullable=True)
    )


class TwitchTimer(BasicSchema, table=True):
    """計時訊息（W-06）"""

    __tablename__ = "twitch_timer"

    id: int | None = Field(default=None, sa_column=Column(Integer, Identity(), primary_key=True))
    twitch_id: int = Field(sa_column=Column(BigInteger, index=True, nullable=False))
    message: str = Field(nullable=False)
    interval_minutes: int = Field(sa_column=Column(Integer, nullable=False))
    min_chat_lines: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("true")))
    updated_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )


class TwitchRegular(BasicSchema, table=True):
    """頻道的常客名單。Twitch 帳號改名後仍以 user_id 辨識。"""

    __tablename__ = "twitch_regular"

    twitch_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    user_login: str = Field(nullable=False)
    user_name: str = Field(nullable=False)
    created_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )


class TwitchModerationFilter(BasicSchema, table=True):
    """單一頻道的過濾器設定。沒有列時使用程式預設值。"""

    __tablename__ = "twitch_moderation_filter"

    twitch_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    kind: str = Field(primary_key=True)
    enabled: bool = Field(nullable=False)
    exempt_level: str = Field(nullable=False)
    params: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    stages: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True)))
    notice: str | None = Field(default=None, sa_column=Column(Text))
    silent: bool = Field(nullable=False)
    updated_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )


class TwitchModerationSetting(BasicSchema, table=True):
    """頻道共用的執法設定。"""

    __tablename__ = "twitch_moderation_setting"

    twitch_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    stages: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    strike_reset_minutes: int = Field(nullable=False)
    raid_pause_seconds: int = Field(nullable=False)
    permit_seconds: int = Field(nullable=False)
    updated_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )


class AIGuild(AIChatSchema, table=True):
    """開放 AI 對話的伺服器；沒有列等同未開放"""

    __tablename__ = "ai_guild"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    enabled: bool = Field(sa_column=Column(Boolean, nullable=False))
    updated_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIChannelDisabled(AIChatSchema, table=True):
    """關閉 AI 對話的頻道（討論串以父頻道判斷）；沒有列等同開啟"""

    __tablename__ = "ai_channel_disabled"

    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    disabled_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIBlockedUser(AIChatSchema, table=True):
    """被 bot 擁有者封鎖、在所有伺服器都不會得到 AI 回應的使用者"""

    __tablename__ = "ai_blocked_user"

    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    blocked_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    note: str | None = Field(default=None, sa_column=Column(String(200), nullable=True))


class AIMessageLog(AIChatSchema, table=True):
    """AI 對話的每次觸發，含 ⏳、❌；保留 30 天。"""

    __tablename__ = "ai_message_log"
    __table_args__ = (
        Index("ix_ai_message_log_at", "at"),
        Index("ix_ai_message_log_guild_id_at", "guild_id", "at"),
        # 話題收攏只掃還沒歸類的紀錄
        Index("ix_ai_message_log_unassigned", "channel_id", "at", postgresql_where=text("topic_id IS NULL")),
        {**AIChatSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    #: 觸發訊息的時間
    at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: 實際的頻道 ID，thread 裡是 thread ID
    channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    kind: str = Field(nullable=False)
    trigger_message_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    trigger_author_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    trigger_content: str = Field(sa_column=Column(Text, nullable=False))
    reply_message_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    reply_content: str | None = Field(default=None, sa_column=Column(Text))
    outcome: str = Field(nullable=False)
    reply_deleted_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))
    #: `starlib.ai_chat.model.FailureKind`；成功或 ⏳ 為 None
    failure_kind: str | None = Field(default=None, sa_column=Column(String))
    #: 主模型的請求次數，含 503
    sent_requests: int | None = Field(default=None, sa_column=Column(Integer))
    input_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    output_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    duration_ms: int | None = Field(default=None, sa_column=Column(Integer))
    config_version: str | None = Field(default=None, sa_column=Column(String(12)))
    #: `starlib.ai_chat.tool_trace` 產生的 `[{name, args, result, ok}]`
    tool_calls: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True)))
    #: 所屬話題；None 表示還沒收攏，0 表示不分析（部署前的紀錄與主動插話）
    topic_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    #: 寫入時成員關閉了記憶，之後重新開啟也不進分析
    analysis_excluded: bool | None = Field(default=None, sa_column=Column(Boolean))


class AIMessagePerson(AIChatSchema, table=True):
    """對話紀錄的原文在哪裡指到哪位成員，只存 ID 與位置；話題分析靠它遮蔽，稱呼之後改掉或清除仍遮得到。"""

    __tablename__ = "ai_message_person"
    __table_args__ = (Index("ix_ai_message_person_user_id", "user_id"), {**AIChatSchema.__table_args__})

    log_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("ai_chat.ai_message_log.id", ondelete="CASCADE"), primary_key=True)
    )
    #: `trigger`（`trigger_content`）或 `reply`（`reply_content`）
    part: str = Field(sa_column=Column(String(7), primary_key=True))
    start: int = Field(sa_column=Column(Integer, primary_key=True, comment="起點，以 Python 字串的字元計"))
    length: int = Field(sa_column=Column(Integer, primary_key=True, comment="長度，以 Python 字串的字元計"))
    user_id: int = Field(sa_column=Column(BigInteger, nullable=False))


class AITopic(AIChatSchema, table=True):
    """一段話題的分析結果；保留 180 天。分析欄位在 `status` 為 done 之前是 None。"""

    __tablename__ = "ai_topic"
    __table_args__ = (
        Index("ix_ai_topic_ended_at", "ended_at"),
        Index("ix_ai_topic_guild_id_ended_at", "guild_id", "ended_at"),
        {**AIChatSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    started_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    ended_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    #: 話題內全部紀錄數
    row_count: int = Field(sa_column=Column(Integer, nullable=False))
    #: 送進分析的則數
    exchange_count: int | None = Field(default=None, sa_column=Column(Integer))
    #: 話題中第一個非空的設定版本
    config_version: str | None = Field(default=None, sa_column=Column(String(12)))
    mixed_version: bool = Field(sa_column=Column(Boolean, nullable=False))
    analyzer_version: str | None = Field(default=None, sa_column=Column(String))
    #: pending、done、skipped、failed
    status: str = Field(nullable=False)
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    next_attempt_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))
    #: yes、no、unclear
    resolved: str | None = Field(default=None, sa_column=Column(String))
    corrected: bool | None = Field(default=None, sa_column=Column(Boolean))
    dissatisfied: bool | None = Field(default=None, sa_column=Column(Boolean))
    #: none、tool、persona、knowledge、other
    category: str | None = Field(default=None, sa_column=Column(String))
    summary: str | None = Field(default=None, sa_column=Column(Text))
    analyzed_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))


class AITopicMember(AIChatSchema, table=True):
    """話題裡有哪些成員：發話的與被提到的。"""

    __tablename__ = "ai_topic_member"
    __table_args__ = (Index("ix_ai_topic_member_user_id", "user_id"), {**AIChatSchema.__table_args__})

    topic_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("ai_chat.ai_topic.id", ondelete="CASCADE"), primary_key=True)
    )
    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True))


class AIConfigVersion(AIChatSchema, table=True):
    """回覆用過的設定版本與內容快照；不清除。"""

    __tablename__ = "ai_config_version"

    version: str = Field(sa_column=Column(String(12), primary_key=True))
    #: 不含伺服器補充說明與 Minecraft 與否的全域版本
    base_version: str = Field(sa_column=Column(String(12), nullable=False))
    first_seen_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    snapshot: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))


class AIMemberNotice(AIChatSchema, table=True):
    """成員看過的 AI 告知；有列表示看過，不分伺服器。"""

    __tablename__ = "ai_member_notice"

    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    kind: str = Field(sa_column=Column(String, primary_key=True))
    shown_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIGuildPersona(AIChatSchema, table=True):
    """伺服器的人格補充說明；沒有列等同沒有補充"""

    __tablename__ = "ai_guild_persona"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    supplement: str = Field(sa_column=Column(Text, nullable=False))
    updated_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIRuntimeConfig(AIChatSchema, table=True):
    """AI 用量上限設定，只有 id=1 一列；沒有列時用 `starlib.ai_chat.quota` 的預設值"""

    __tablename__ = "ai_runtime_config"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_ai_runtime_config_single_row"),
        {**AIChatSchema.__table_args__},
    )

    id: int = Field(sa_column=Column(Integer, primary_key=True, autoincrement=False))
    daily_token_limit: int = Field(sa_column=Column(Integer, nullable=False))
    per_minute_limit: int = Field(sa_column=Column(Integer, nullable=False))
    proactive_cooldown_seconds: int = Field(sa_column=Column(Integer, nullable=False))
    daily_call_limit: int = Field(sa_column=Column(Integer, nullable=False))
    updated_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIUsageDaily(AIChatSchema, table=True):
    """每個台灣日期、伺服器、成員的 AI 用量；主動插話記在 user_id=0。永久保留。"""

    __tablename__ = "ai_usage_daily"

    day: date = Field(sa_column=Column(Date, primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    calls: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    limited: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))


class AIKeyUsageDaily(AIChatSchema, table=True):
    """整把 Gemini key 每個太平洋日期的呼叫次數（Google 的每日次數在太平洋時間午夜重置）"""

    __tablename__ = "ai_key_usage_daily"

    day: date = Field(sa_column=Column(Date, primary_key=True))
    calls: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))


class AIProposal(AIChatSchema, table=True):
    """AI 對話提出的設定變更提案；View 以 `message_id` 找到該列更新狀態。"""

    __tablename__ = "ai_proposal"
    __table_args__ = (
        Index("ix_ai_proposal_message_id", "message_id"),
        {**AIChatSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    created_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    user_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: 貼出提案的 bot 訊息
    message_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: `[{key, label, before, after, result}]`；result 在確認前為 null，確認後成功為 "ok"，失敗為顯示的原因
    items: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    #: pending、applied、cancelled、expired
    status: str = Field(nullable=False)
    decided_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))


class AISafetyEvent(AIChatSchema, table=True):
    """被 Gemini safety 擋下的 AI 對話；保留 30 天。"""

    __tablename__ = "ai_safety_event"
    __table_args__ = (
        Index("ix_ai_safety_event_at", "at"),
        {**AIChatSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    #: 寫入的時間，與觸發只差模型呼叫的時間；要對照對話紀錄用 trigger_message_id
    at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: 實際的頻道 ID，thread 裡是 thread ID
    channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: 主動插話時為 None
    user_id: int | None = Field(default=None, sa_column=Column(BigInteger))
    kind: str = Field(nullable=False)
    trigger_message_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: 送給模型的完整對話文字
    context: str = Field(sa_column=Column(Text, nullable=False))
    #: 模型例外的完整文字（含 provider 回應），擋下原因由 `starlib.ai_chat.model.failure_reason` 解析
    detail: str = Field(sa_column=Column(Text, nullable=False))


class AIMemory(AIChatSchema, table=True):
    """成員本人說過關於自己的事；跨伺服器共用，每人最多 100 條，超過時刪最舊的。"""

    __tablename__ = "ai_memory"
    __table_args__ = (
        Index("ix_ai_memory_user_id", "user_id"),
        {**AIChatSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    user_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    content: str = Field(sa_column=Column(String(200), nullable=False))
    #: 這條記憶是在哪個伺服器說的；其他人問起時只回答同一個伺服器的記憶
    source_guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    created_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIMemoryPref(AIChatSchema, table=True):
    """成員的記憶偏好；沒有列等同開啟記憶。"""

    __tablename__ = "ai_memory_pref"

    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    disabled: bool = Field(sa_column=Column(Boolean, nullable=False))
    updated_at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class AIMemberStyle(AIChatSchema, table=True):
    """成員跟星羽說好的相處方式（稱呼、語氣、梗），只在說好的伺服器生效。

    `*_at` 是造成該值的訊息時間，取消與刪除是「值清空、時間更新」：晚完成的舊抽取蓋不掉較新的結果。
    """

    __tablename__ = "ai_member_style"

    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    address: str | None = Field(default=None, sa_column=Column(String(12)))
    #: 來源是 `member`（本人說的）或 `owner`（bot 擁有者在後台寫的）
    address_source: str | None = Field(default=None, sa_column=Column(String(8)))
    address_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True)))
    tone: str | None = Field(default=None, sa_column=Column(String(16)))
    tone_source: str | None = Field(default=None, sa_column=Column(String(8)))
    tone_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True)))
    #: `{"text": str, "source": "member" | "owner"}`，舊的在前
    jokes: list[dict[str, str]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    jokes_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True)))


class TwitchEnforcementLog(BasicSchema, table=True):
    """聊天室過濾器每次嘗試的處罰，包括失敗的嘗試。"""

    __tablename__ = "twitch_enforcement_log"
    __table_args__ = (
        Index("ix_twitch_enforcement_log_twitch_id_at", "twitch_id", "at"),
        {**BasicSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(), primary_key=True))
    twitch_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    user_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    user_login: str = Field(nullable=False)
    user_name: str = Field(nullable=False)
    filter: str = Field(nullable=False)
    strike: int = Field(nullable=False)
    action: str = Field(nullable=False)
    duration: int | None = Field(default=None)
    message: str = Field(sa_column=Column(Text, nullable=False))
    status: str = Field(nullable=False)
    lifted_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))


class TwitchEventResponse(BasicSchema, table=True):
    """事件回應（W-07）；沒有資料列時視為開啟並使用程式碼裡的預設文字"""

    __tablename__ = "twitch_event_response"

    twitch_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    #: stream_online、follow、subscribe、resubscribe、gift、raid
    event_kind: str = Field(primary_key=True)
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("true")))
    template: str = Field(nullable=False)
    updated_at: datetime = Field(
        default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False, server_default=text("now()"))
    )


class TwitchChannelAudit(BasicSchema, table=True):
    """頻道設定的修改紀錄；刪除頻道資料時保留"""

    __tablename__ = "twitch_channel_audit"
    __table_args__ = (
        Index("ix_twitch_channel_audit_twitch_id_at", "twitch_id", "at"),
        {**BasicSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, Identity(), primary_key=True))
    twitch_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    #: twitch、discord、domalyze
    actor_platform: str = Field(nullable=False)
    actor_id: str = Field(nullable=False)
    actor_name: str = Field(nullable=False)
    #: dashboard、chat
    source: str = Field(nullable=False)
    #: command、timer、event_response、forward、channel（整個頻道的操作，例如刪除所有資料）
    target_kind: str = Field(nullable=False)
    target_key: str = Field(nullable=False)
    #: create、update、delete
    action: str = Field(nullable=False)
    before: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB))
    after: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB))


class TwitchAutomodBlock(BasicSchema, table=True):
    """bot 發言前被 AutoMod 擋下（或檢查失敗）的訊息；每個頻道只留最新 100 筆"""

    __tablename__ = "twitch_automod_block"
    __table_args__ = (
        Index("ix_twitch_automod_block_twitch_id_at", "twitch_id", "at"),
        {**BasicSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, Identity(), primary_key=True))
    twitch_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    at: datetime = Field(default_factory=nowtz, sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    #: command、timer、event_response
    source_kind: str = Field(nullable=False)
    source_key: str = Field(nullable=False)
    text: str = Field(nullable=False)
    #: automod、check_failed
    reason: str = Field(nullable=False)


class InviteRecord(AlchemyBasicSchema):
    __tablename__ = "invite_record"

    invited_user: int = Column(BigInteger, primary_key=True)
    invite_guild: int = Column(BigInteger, primary_key=True)
    inviter_user: int = Column(BigInteger, primary_key=True)
    invite_time: datetime = Column(TIMESTAMP(True, 0))
    invite_code: str = Column(String(255))


class PushRecord(BasicSchema, table=True):
    __tablename__ = "push_record"

    channel_id: str = Field(sa_column=Column(String(255), primary_key=True))
    push_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), default=datetime.min.replace(tzinfo=UTC)))
    expire_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), default=datetime.min.replace(tzinfo=UTC)))
    secret: str | None = Field(sa_column=Column(String(255), nullable=True))

    @property
    def is_expired(self) -> bool:
        return self.expire_at < nowtz() if self.expire_at else True


class ReactionRoleMessage(AlchemyBasicSchema):
    __tablename__ = "reaction_role_message"

    guild_id: int = Column(BigInteger, primary_key=True)
    channel_id: int = Column(BigInteger, primary_key=True)
    message_id: int = Column(BigInteger, primary_key=True)
    #: 訊息內容的 JSON（R-02 起寫入，供重新發送用）；舊資料與指令建立的紀錄為 None
    content_json: str | None = mapped_column(Text, nullable=True, default=None)


class ReactionRoleOption(AlchemyBasicSchema):
    __tablename__ = "reaction_role"

    message_id: int = Column(BigInteger, primary_key=True)
    role_id: int = Column(BigInteger, primary_key=True)
    title: str = Column(String(255))
    description: str | None = Column(String(255), nullable=True)
    emoji: str | None = Column(String(255), nullable=True)
    style: int | None = Column(SmallInteger, nullable=True)
    #: 按鈕在訊息裡的順序，由小到大
    position: int = mapped_column(SmallInteger, nullable=False, default=0)


class Giveaway(BasicSchema, table=True):
    __tablename__ = "giveaway_data"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger))
    channel_id: int = Field(sa_column=Column(BigInteger))
    message_id: int | None = Field(sa_column=Column(BigInteger))
    creator_id: int = Field(sa_column=Column(BigInteger))
    prize_name: str = Field(sa_column=Column(String))
    winner_count: int = Field(sa_column=Column(Integer))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    end_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0)))
    is_on: bool = Field(sa_column=Column(Boolean), default=True)
    description: str | None = Field(sa_column=Column(String(255)))
    redraw_count: int = Field(sa_column=Column(Integer, nullable=True), default=0)

    MAX_DURATION: ClassVar[timedelta] = timedelta(days=28)
    """抽獎最長持續時間，超過或未設定結束時間時以建立後這段時間為準"""

    @property
    def deadline(self) -> datetime:
        """實際開獎時間：設定的結束時間，未設定或超過上限時以建立後 28 天為準"""
        limit = self.created_at + self.MAX_DURATION
        if self.end_at and self.end_at < limit:
            return self.end_at
        return limit


class GiveawayUser(DiscordUsersSchema, table=True):
    __tablename__ = "user_giveaway"

    giveaway_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    user_weight: int = Field(sa_column=Column(Integer))
    join_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    is_winner: bool = Field(sa_column=Column(Boolean), default=False)


class User(AlchemyBasicSchema):
    __tablename__ = "users"

    id: int = Base.auto_id_column()
    name: str = mapped_column(String, nullable=False, default=None)
    age: int = mapped_column(Integer, default=None)

    # 建立關聯：一個使用者對應多篇貼文
    posts: list[Post] = relationship(back_populates="user", init=False)


class Post(AlchemyBasicSchema):
    __tablename__ = "posts"

    id: int = Base.auto_id_column()
    title: str = Column(String, nullable=False)
    content: str = Column(String, nullable=False)
    created_at: datetime = Column(TIMESTAMP(precision=0), nullable=False)  # 只記錄到秒
    user_id: int = Column(Integer, ForeignKey(User.id), nullable=False)  # type: ignore

    # 建立反向關聯
    user: User = relationship(back_populates="posts", init=False)


#: 自動禁言設定的預設與範圍：資料庫欄位為 NULL 時視為預設值；後台與 `/server setting` 共用同一組驗證
AUTO_TIMEOUT_DEFAULT_TIMES = 3
AUTO_TIMEOUT_DEFAULT_SECONDS = 600
AUTO_TIMEOUT_TIMES_RANGE = (1, 20)
AUTO_TIMEOUT_SECONDS_RANGE = (60, 7 * 24 * 3600)  # 須為整分鐘


class GuildSetting(GuildsSchema, table=True):
    __tablename__ = "server_setting"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    #: 警告累計幾次自動禁言（自動禁言的 N）；NULL 視為預設
    timeout_after_warning_times: int | None
    voice_time_counter: bool | None
    auto_timeout_enabled: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false"))
    )
    #: 自動禁言時長（秒）；NULL 視為預設
    auto_timeout_seconds: int | None = Field(default=None, sa_column=Column(Integer))


class GuildInternalConfig(GuildsSchema, table=True):
    __tablename__ = "guild_internal_configs"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    enable_drive_share: bool = Field(sa_column=Column(Boolean, default=False))
    enable_mcserver: bool = Field(sa_column=Column(Boolean, default=False))


# 以下 8 張是伺服器功能設定：列存在才代表該伺服器啟用該功能，欄位一律必填，所以開了功能卻缺 ID 或缺文字寫不進資料庫。
# 讀取與寫入見 `starlib/guild_features.py`、`scripts/seed_guild_features.py`。


class KeywordGuardRow(GuildsSchema, table=True):
    __tablename__ = "keyword_guard"
    __table_args__ = (
        CheckConstraint("pattern <> ''", name="ck_keyword_guard_pattern"),
        CheckConstraint("strict_pattern <> ''", name="ck_keyword_guard_strict_pattern"),
        CheckConstraint("warning_text <> ''", name="ck_keyword_guard_warning_text"),
        CheckConstraint("timeout_reason <> ''", name="ck_keyword_guard_timeout_reason"),
        {**GuildsSchema.__table_args__},
    )

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    pattern: str = Field(sa_column=Column(Text, nullable=False))
    strict_pattern: str = Field(sa_column=Column(Text, nullable=False))
    warning_text: str = Field(sa_column=Column(Text, nullable=False))
    timeout_reason: str = Field(sa_column=Column(Text, nullable=False))


class KeywordGuardRoleRow(GuildsSchema, table=True):
    __tablename__ = "keyword_guard_role"
    __table_args__ = (
        CheckConstraint("mode IN ('exempt', 'strict')", name="ck_keyword_guard_role_mode"),
        {**GuildsSchema.__table_args__},
    )

    guild_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("guilds.keyword_guard.guild_id", ondelete="CASCADE"), primary_key=True)
    )
    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    mode: str = Field(sa_column=Column(Text, nullable=False))


class NicknameRoleRow(GuildsSchema, table=True):
    __tablename__ = "nickname_role"
    __table_args__ = (
        CheckConstraint("pattern <> ''", name="ck_nickname_role_pattern"),
        {**GuildsSchema.__table_args__},
    )

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    role_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    pattern: str = Field(sa_column=Column(Text, nullable=False))


class CupManagedRole(GuildsSchema, table=True):
    __tablename__ = "cup_managed_role"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))


class RoleDividerRow(GuildsSchema, table=True):
    __tablename__ = "role_divider"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    role_id: int = Field(sa_column=Column(BigInteger, nullable=False))


class JailConfigRow(GuildsSchema, table=True):
    __tablename__ = "jail_config"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    role_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    log_channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    jail_channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))


class RoleCountDefaultUserRow(GuildsSchema, table=True):
    __tablename__ = "role_count_default_user"

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    user_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))


class BirthdayMessageRow(GuildsSchema, table=True):
    """生日是每年重複的月日、沒有年份，所以時間欄位用 smallint 而不用 timestamp。"""

    __tablename__ = "birthday_message"
    __table_args__ = (
        CheckConstraint("month BETWEEN 1 AND 12", name="ck_birthday_message_month"),
        CheckConstraint("day BETWEEN 1 AND 31", name="ck_birthday_message_day"),
        CheckConstraint("hour BETWEEN 0 AND 23", name="ck_birthday_message_hour"),
        CheckConstraint("minute BETWEEN 0 AND 59", name="ck_birthday_message_minute"),
        CheckConstraint("message <> ''", name="ck_birthday_message_message"),
        {**GuildsSchema.__table_args__},
    )

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    channel_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    month: int = Field(sa_column=Column(SmallInteger, nullable=False))
    day: int = Field(sa_column=Column(SmallInteger, nullable=False))
    hour: int = Field(sa_column=Column(SmallInteger, nullable=False))
    minute: int = Field(sa_column=Column(SmallInteger, nullable=False))
    message: str = Field(sa_column=Column(Text, nullable=False))


class InfoVpnRow(GuildsSchema, table=True):
    __tablename__ = "info_vpn"
    __table_args__ = (
        CheckConstraint("content <> ''", name="ck_info_vpn_content"),
        {**GuildsSchema.__table_args__},
    )

    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True, autoincrement=False))
    content: str = Field(sa_column=Column(Text, nullable=False))


class BotRuntimeConfig(BasicSchema, table=True):
    __tablename__ = "bot_runtime_config"

    id: int = Field(sa_column=Column(Integer, primary_key=True, autoincrement=False, default=1))
    activity: str = Field(sa_column=Column(String, nullable=False))
    updated_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), server_default=text("now()")))


class MemorialDay(BasicSchema, table=True):
    __tablename__ = "memorial_days"

    day_id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    discord_id: int = Field(sa_column=Column(BigInteger))
    target_date: date
    name: str


class UserIPDetails(BasicSchema, table=True):
    __tablename__ = "user_ip_details"

    ip: str = Field(sa_column=Column(CIDR, primary_key=True))
    last_seen: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    discord_id: int | None = Field(sa_column=Column(BigInteger))
    address: str | None = Field(sa_column=Column(String))
    mac: str | None = Field(sa_column=Column(MACADDR))
    name: str | None = Field(sa_column=Column(String))
    registration_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0)))


class TicketChannelLobby(BasicSchema, table=True):
    __tablename__ = "ticket_channel_lobby"
    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    category_id: int = Field(sa_column=Column(BigInteger))
    guild_id: int = Field(sa_column=Column(BigInteger))
    message_id: int = Field(sa_column=Column(BigInteger))
    #: 私人頻道所在的分類；`category_id` 是大廳頻道自己的分類，兩者語意不同。舊資料由 ALTER 回填為 category_id
    ticket_category_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    name_prefix: str = Field(
        default="ticket", sa_column=Column(String(20), nullable=False, default="ticket", server_default="ticket")
    )
    one_per_user: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, default=True, server_default=text("true"))
    )
    max_open: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    next_number: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1, server_default=text("1")))
    #: 大廳訊息內容的 JSON（P-02 起寫入）；None 沿用預設內容
    content_json: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    button_label: str | None = Field(default=None, sa_column=Column(String(80), nullable=True))
    button_emoji: str | None = Field(default=None, sa_column=Column(String(100), nullable=True))
    #: 大廳被移除的時間（P-02 寫入）；非 None 的大廳不列出也不能開單
    removed_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0), nullable=True))


class TicketLobbyManagerRole(BasicSchema, table=True):
    __tablename__ = "ticket_lobby_manager_role"

    lobby_channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True))


class TicketChannel(BasicSchema, table=True):
    __tablename__ = "ticket_channel"

    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger))
    creator_id: int = Field(sa_column=Column(BigInteger))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    closed_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0)))
    closer_id: int | None = Field(sa_column=Column(BigInteger))
    view_message_id: int | None = Field(sa_column=Column(BigInteger))
    #: 所屬大廳的頻道 ID；None 表示未歸屬
    lobby_channel_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    #: 流水號（P-03 起寫入）；既有頻道為 None
    number: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    #: 鎖定前各覆寫目標的 send_messages（P-04 寫入）；None 表示沒有保存值
    locked_overwrites_json: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class VoiceTime(BasicSchema, table=True):
    __tablename__ = "voice_time"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    total_minute: timedelta = Field(sa_column=Column(Interval, default=timedelta()))


class Party(IdbaseSchema, table=True):
    __tablename__ = "party_datas"

    party_id: int = Field(sa_column=Column(Integer, primary_key=True))
    party_name: str = Field(sa_column=Column(String))
    role_id: int = Field(sa_column=Column(BigInteger))
    creator_id: int = Field(sa_column=Column(BigInteger))
    created_at: date = Field(sa_column=Column(Date))

    members: list[UserParty] = Relationship(back_populates="party")


class DiscordRegistration(IdbaseSchema, table=True):
    __tablename__ = "discord_registrations"

    registrations_id: int = Field(sa_column=Column(Integer, primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger))
    role_id: int = Field(sa_column=Column(BigInteger))

    members: list[DiscordUser] = Relationship(back_populates="registration")


class TRPGStoryPlot(IdbaseSchema, table=True):
    __tablename__ = "trpg_storyplots"

    id: int = Field(sa_column=Column(Integer, primary_key=True))
    title: str = Field(sa_column=Column(String))
    content: str = Field(sa_column=Column(Text))
    options: list[TRPGStoryOption] = Relationship(back_populates="plot")


class TRPGStoryOption(IdbaseSchema, table=True):
    __tablename__ = "trpg_plot_options"

    plot_id: int = Field(sa_column=Column(Integer, ForeignKey("stardb_idbase.trpg_storyplots.id"), primary_key=True))
    option_id: int = Field(sa_column=Column(Integer, primary_key=True))
    option_title: str = Field(sa_column=Column(String))
    lead_to_plot: int | None = Field(sa_column=Column(Integer))
    check_ability: int | None = Field(sa_column=Column(Integer))
    san_check_fall_dice: str | None = Field(sa_column=Column(String))
    success_plot: int | None = Field(sa_column=Column(Integer))
    fail_plot: int | None = Field(sa_column=Column(Integer))
    plot: TRPGStoryPlot = Relationship(back_populates="options")


class TRPGCharacter(IdbaseSchema, table=True):
    __tablename__ = "trpg_characters"

    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    character_name: str = Field(sa_column=Column(String))

    abilities: list[TRPGCharacterAbility] = Relationship(back_populates="character")


class TRPGCharacterAbility(IdbaseSchema, table=True):
    __tablename__ = "trpg_character_abilities"

    discord_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("stardb_idbase.trpg_characters.discord_id"), primary_key=True)
    )
    ability_id: int = Field(
        sa_column=Column(Integer, ForeignKey("stardb_idbase.trpg_abilities.ability_id"), primary_key=True)
    )
    san_lower_limit: int = Field(sa_column=Column(Integer))
    value: int = Field(sa_column=Column(Integer))

    character: TRPGCharacter = Relationship(back_populates="abilities")
    ability: TRPGAbility = Relationship(back_populates="characters")


class TRPGAbility(IdbaseSchema, table=True):
    __tablename__ = "trpg_abilities"

    ability_id: int = Field(sa_column=Column(Integer, primary_key=True))
    ability_name: str = Field(sa_column=Column(String))

    characters: list[TRPGCharacterAbility] = Relationship(back_populates="ability")


class WarningTypeRow(IdbaseSchema, table=True):
    __tablename__ = "warning_type"

    id: int = Field(sa_column=Column(SmallInteger, primary_key=True))
    name: str = Field(sa_column=Column(String))


class BackupRole(BackupSchema, table=True):
    __tablename__ = "roles_backup"

    role_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    role_name: str = Field(sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    guild_id: int = Field(sa_column=Column(BigInteger))
    colour_r: int = Field(sa_column=Column(Integer))
    colour_g: int = Field(sa_column=Column(Integer))
    colour_b: int = Field(sa_column=Column(Integer))
    description: str = Field(sa_column=Column(String))

    members: list[BackupRoleUser] = Relationship(back_populates="role")

    def embed(self, bot: discord.Bot):
        embed = BotEmbed.simple(self.role_name, self.description)
        embed.add_field(name="創建於", value=self.created_at.strftime("%Y/%m/%d %H:%M:%S"))
        embed.add_field(name="顏色", value=f"({self.colour_r}, {self.colour_g}, {self.colour_b})")
        if bot and self.members:
            user_list = list()
            for user in self.members:
                user = bot.get_user(user.discord_id)
                if user:
                    user_list.append(user.mention)
            embed.add_field(name="成員", value=",".join(user_list), inline=False)

        return embed


class BackupRoleUser(BackupSchema, table=True):
    __tablename__ = "role_user_backup"

    role_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("stardb_backup.roles_backup.role_id"), primary_key=True)
    )
    discord_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    role: BackupRole = Relationship(back_populates="members")


class BackupCategory(BackupSchema, table=True):
    __tablename__ = "category_backup"

    category_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    name: str = Field(sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    guild_id: int = Field(sa_column=Column(BigInteger))
    description: str | None = Field(sa_column=Column(String))

    def embed(self, bot: discord.Bot):
        embed = BotEmbed.simple(self.name, self.description)
        embed.add_field(name="創建於", value=self.created_at.strftime("%Y/%m/%d %H:%M:%S"))
        return embed


class BackupChannel(BackupSchema, table=True):
    __tablename__ = "channel_backup"

    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    name: str = Field(sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    guild_id: int = Field(sa_column=Column(BigInteger))
    category_id: int | None = Field(sa_column=Column(BigInteger))
    description: str | None = Field(sa_column=Column(String))

    def embed(self, bot: discord.Bot):
        embed = BotEmbed.simple(self.name, self.description)
        embed.add_field(name="創建於", value=self.created_at.strftime("%Y/%m/%d %H:%M:%S"))
        return embed


class BackupMessage(BackupSchema, table=True):
    __tablename__ = "message_backup"

    message_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    channel_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    content: str | None = Field(sa_column=Column(Text))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    author_id: int = Field(sa_column=Column(BigInteger))
    description: str | None = Field(sa_column=Column(String))

    def embed(self, bot: discord.Bot):
        user = bot.get_user(self.author_id)
        embed = BotEmbed.simple(f"Message from {user.name if user else self.author_id}", self.content or "No content")
        embed.add_field(name="Created at", value=self.created_at.strftime("%Y/%m/%d %H:%M:%S"))
        return embed


class UsersCountRecord(BackupSchema, table=True):
    __tablename__ = "users_count_backup"

    record_date: date = Field(sa_column=Column(Date, primary_key=True))
    shard_id: int | None = Field(sa_column=Column(SmallInteger))
    users_count: int = Field(sa_column=Column(Integer))
    servers_count: int = Field(sa_column=Column(Integer))


class GuildMembershipEvent(BackupSchema, table=True):
    """bot 加入、離開伺服器的歷史紀錄。

    `source` 是 `gateway` 時 `at` 是事件發生的時間；`startup` 是啟動時比對補記的：
    加入用 bot 在該伺服器的 `joined_at`，時間準確；離開只知道是在離線期間，`at` 是發現的時間。
    """

    __tablename__ = "guild_membership_events"
    __table_args__ = (
        Index("ix_guild_membership_events_guild_at", "guild_id", "at"),
        {**BackupSchema.__table_args__},
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, Identity(), primary_key=True))
    guild_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    guild_name: str | None = Field(default=None, sa_column=Column(String))
    event: str = Field(sa_column=Column(String, nullable=False))
    member_count: int | None = Field(default=None, sa_column=Column(Integer))
    at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))
    source: str = Field(sa_column=Column(String, nullable=False))


class BotToken(TokensSchema, table=False):
    __tablename__ = "bot_token2"

    api_type: APIType = Field(sa_column=Column(SmallInteger, primary_key=True))
    token_seq: int = Field(sa_column=Column(SmallInteger, primary_key=True))
    client_id: str | None = Field(sa_column=Column(String))
    client_secret: str | None = Field(sa_column=Column(String))
    access_token: str | None = Field(sa_column=Column(String))
    refresh_token: str | None = Field(sa_column=Column(String))
    revoke_token: str | None = Field(sa_column=Column(String))
    redirect_uri: str | None = Field(sa_column=Column(String))
    callback_uri: str | None = Field(sa_column=Column(String))
    expires_at: datetime | None = Field(sa_column=Column(TIMESTAMP(True, 0)))


class Credential(TokensSchema, table=True):
    __tablename__ = "credential"

    id: int = Field(sa_column=Column(Integer, Identity(), primary_key=True))
    type: CredentialType = Field(sa_column=Column(SmallInteger, nullable=False))
    source: APIType = Field(sa_column=Column(SmallInteger, nullable=False))
    source_seq: int
    client_name: str
    # created_at: datetime
    # updated_at: datetime


class IdentifierSecret(TokensSchema, table=True):
    __tablename__ = "id_secret"

    credential_id: int = Field(sa_column=Column(Integer, ForeignKey("credentials.credential.id"), primary_key=True))
    client_id: str = Field(sa_column=Column(String, unique=True, nullable=False))
    client_secret: str = Field(sa_column=Column(String, nullable=False))


class AccessToken(TokensSchema, table=True):
    __tablename__ = "access_token"

    credential_id: int = Field(sa_column=Column(Integer, ForeignKey("credentials.credential.id"), primary_key=True))
    access_token: str = Field(sa_column=Column(String, nullable=False))
    expires_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))

    @property
    def valid(self):
        return not self.expires_at or self.expires_at > nowtz()


class OAuthClient(TokensSchema, table=True):
    __tablename__ = "oauth_client"

    credential_id: int = Field(sa_column=Column(Integer, ForeignKey("credentials.credential.id"), primary_key=True))
    client_id: str = Field(sa_column=Column(String, nullable=False))
    client_secret: str = Field(sa_column=Column(String, nullable=False))
    redirect_uri: str = Field(sa_column=Column(String, nullable=False))
    callback_uri: str = Field(sa_column=Column(String))
    grant_types: str = Field(sa_column=Column(String))
    default_scopes: list[str] = Field(sa_column=Column(ARRAY(String)))


class OAuthToken(TokensSchema, table=True):
    __tablename__ = "oauth_token"

    user_id: str = Field(sa_column=Column(String, primary_key=True))
    client_credential_id: int = Field(
        sa_column=Column(Integer, ForeignKey("credentials.oauth_client.credential_id"), primary_key=True)
    )
    access_token: str = Field(sa_column=Column(String))
    refresh_token: str = Field(sa_column=Column(String))
    scope: list[str] = Field(sa_column=Column(ARRAY(String)))
    expires_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))
    #: 最近一次續期被 Twitch 拒絕（refresh token 已失效）的時間；續期成功或重新授權時清為 null（O-05）
    refresh_failed_at: datetime | None = Field(default=None, sa_column=Column(TIMESTAMP(True, 0)))

    @property
    def valid(self):
        return self.expires_at > nowtz()


class DashboardSession(TokensSchema, table=True):
    """後台的登入 session；名稱與頭像在登入時存下，之後不再用使用者的授權去查。

    身分是 Discord 帳號或 Twitch 帳號至少一個；析域登入但帳號沒有連結 Discord 時，兩者皆空，由 account_id 代表身分。
    """

    __tablename__ = "dashboard_session"
    __table_args__ = (
        CheckConstraint(
            "discord_user_id IS NOT NULL OR twitch_user_id IS NOT NULL "
            "OR (login_method = 'domalyze' AND account_id IS NOT NULL)",
            name="ck_dashboard_session_identity",
        ),
        Index("ix_dashboard_session_twitch_user_id", "twitch_user_id"),
        {**TokensSchema.__table_args__},
    )

    session_id: str = Field(sa_column=Column(String, primary_key=True))
    discord_user_id: str | None = Field(default=None, sa_column=Column(String, nullable=True, index=True))
    twitch_user_id: str | None = Field(default=None, sa_column=Column(String))
    twitch_login: str | None = Field(default=None, sa_column=Column(String))
    twitch_name: str | None = Field(default=None, sa_column=Column(String))
    twitch_avatar: str | None = Field(default=None, sa_column=Column(String))
    #: discord、domalyze 或 twitch；via_domalyze 與它同步寫入
    login_method: str = Field(
        default="discord", sa_column=Column(String, nullable=False, server_default=text("'discord'"))
    )
    name: str = Field(sa_column=Column(String, nullable=False))
    avatar: str | None = Field(default=None, sa_column=Column(String))
    created_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False), default_factory=lambda: nowtz())
    last_used_at: datetime = Field(
        sa_column=Column(TIMESTAMP(True, 0), nullable=False), default_factory=lambda: nowtz()
    )
    # 這個 session 帶的析域帳號（auth server 暫時不可用時以此為準）；via_domalyze 表示是析域登入建立的
    account_id: UUID | None = Field(default=None, sa_column=Column(PG_UUID(as_uuid=True)))
    via_domalyze: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    #: 建立這個析域 session 的 ID token 的 sid，登出事件靠它找到 session；其他登入方式為 None。
    #: repr=False：物件的 repr 會進 Sentry 的區域變數
    oidc_sid: str | None = Field(default=None, repr=False, sa_column=Column(String, index=True))


class RevokedOidcSid(TokensSchema, table=True):
    """auth server 已通知登出的 OIDC sid；到期前不能再用它建立 session。"""

    __tablename__ = "revoked_oidc_sid"

    oidc_sid: str = Field(repr=False, sa_column=Column(String, primary_key=True))
    expires_at: datetime = Field(sa_column=Column(TIMESTAMP(True, 0), nullable=False))


class WebSubConfig(TokensSchema, table=True):
    __tablename__ = "websub_config"
    credential_id: int = Field(foreign_key="credentials.credential.id", primary_key=True)
    callback_uri: str
    hub_secret: str | None = None


class WebsubInstance(TokensSchema, table=True):
    __tablename__ = "websub_instance"
    id: int | None = Field(default=None, primary_key=True)
    config_id: int = Field(foreign_key="credentials.websub_config.credential_id")
    topic: str
    lease_seconds: int | None = None
    expires_at: datetime | None = None
    hub_mode: str | None = None
    status: str | None = None
    hub_challenge: str | None = None


class CommunityCache(CacheSchema, table=True):
    """社群快取資料表"""

    __tablename__ = "community_cache"

    notify_type: NotifyCommunityType = Field(sa_column=Column(Integer, primary_key=True))
    community_id: str = Field(sa_column=Column(String, primary_key=True))
    value: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class NotifyCache(CacheSchema, table=True):
    """通知快取資料表"""

    __tablename__ = "notify_cache"

    notify_type: NotifyChannelType = Field(sa_column=Column(Integer, primary_key=True))
    value: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class YoutubeCache(CacheSchema, table=True):
    """YouTube快取資料表"""

    __tablename__ = "youtube_cache"

    video_id: str = Field(sa_column=Column(String, primary_key=True))
    scheduled_live_start: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class LOLGameCache(CacheSchema, table=True):
    """LOL遊戲快取資料表"""

    __tablename__ = "lol_game_cache"

    puuid: str = Field(sa_column=Column(String, primary_key=True))
    newest_game_time: datetime = Field(sa_column=Column(TIMESTAMP(True, 0)))


class LOLChampionLookup(LookupsSchema, table=True):
    """LOL英雄名稱對照表"""

    __tablename__ = "lol_champion"

    id: int = Field(sa_column=Column(Integer, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))
    name_en: str = Field(sa_column=Column(String))


class LOLRoadLookup(LookupsSchema, table=True):
    """LOL路線名稱對照表"""

    __tablename__ = "lol_road"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class LOLModLookup(LookupsSchema, table=True):
    """LOL遊戲模式名稱對照表"""

    __tablename__ = "lol_mod"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class LOLTypeLookup(LookupsSchema, table=True):
    """LOL遊戲類型名稱對照表"""

    __tablename__ = "lol_type"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class LOLMapLookup(LookupsSchema, table=True):
    """LOL地圖名稱對照表"""

    __tablename__ = "lol_map"

    id: int = Field(sa_column=Column(Integer, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))
    name_en: str = Field(sa_column=Column(String))


class LOLSummonerSpellLookup(LookupsSchema, table=True):
    """LOL召喚師技能名稱對照表"""

    __tablename__ = "lol_summoner_spell"

    id: int = Field(sa_column=Column(Integer, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))
    name_en: str = Field(sa_column=Column(String))


class LOLRuneLookup(LookupsSchema, table=True):
    """LOL符文名稱對照表"""

    __tablename__ = "lol_rune"

    id: int = Field(sa_column=Column(Integer, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))
    name_en: str = Field(sa_column=Column(String))


class ApexMapLookup(LookupsSchema, table=True):
    """Apex地圖名稱對照表"""

    __tablename__ = "apex_map"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class ApexEventLookup(LookupsSchema, table=True):
    """Apex事件名稱對照表"""

    __tablename__ = "apex_event"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class ApexCraftingItem(LookupsSchema, table=True):
    """Apex製作物品名稱對照表"""

    __tablename__ = "apex_crafting_item"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class DiscordPermissionLookup(LookupsSchema, table=True):
    """Discord權限名稱對照表"""

    __tablename__ = "discord_permission"

    name_en: str = Field(sa_column=Column(String, primary_key=True))
    name_tw: str = Field(sa_column=Column(String))


class WarningList(ListObject[UserModerate]):
    def __init__(self, items: list[UserModerate], discord_id: int):
        super().__init__(items)
        self.discord_id = discord_id

    def display(self, bot: discord.Bot, user: discord.User | None = None) -> discord.Embed:
        """生成警告單列表的嵌入消息

        Args:
            bot (discord.Bot): 由Bot取得使用者與伺服器訊息
            user (discord.User | None, optional): 若機器人找不到使用者，則使用此參數指定使用者。預設為None。

        Returns:
            discord.Embed
        """
        user = bot.get_user(self.discord_id) or user
        embed = BotEmbed.general(
            f"{user.name if user else f'<@{self.discord_id}>'} 的警告單列表（共{len(self.items)}筆）",
            user.display_avatar.url if user else None,
        )
        for i in self.items:
            name, value = i.display_embed_field(bot)
            embed.add_field(name=name, value=value)
        return embed
