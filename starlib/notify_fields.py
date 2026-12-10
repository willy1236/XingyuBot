"""通知種類的欄位對照：後台所有卡共用的種類鍵、顯示名稱與可用欄位。

NotifyChannelType（1～13）和 NotifyCommunityType（1～5）的整數值會重疊，所以後台一律用字串種類鍵
`channel:<值>`、`community:<值>`。有效的種類只有下面表列的那些；已廢棄的 DynamicVoice（9）與資料庫裡
不在表內的種類，parse_key 會拒絕，一覽也會略過。
"""

from dataclasses import dataclass
from typing import Literal

import discord

from .database import NotifyChannelType, NotifyCommunityType, PlatformType
from .fileDatabase import Jsondb
from .guild_validity import channel_invalid_reason, role_invalid_reason

#: Discord 訊息內容上限
MESSAGE_MAX_LENGTH = 2000

type Fields = dict[str, int | str | None]


@dataclass(frozen=True)
class NotifySpec:
    key: str
    kind: Literal["channel", "community"]
    type_value: int
    name: str
    #: 身分組、自訂文字是否為該種類用得到的欄位。資料庫可能存著沒打勾的值，後台不顯示也不改
    has_role: bool
    has_message: bool
    #: 定時通知：持續編輯同一則訊息，頻道需要 Read Message History
    scheduled: bool = False
    #: 社群推播的平台，頻道通知為 None
    platform: PlatformType | None = None

    @property
    def channel_type(self) -> NotifyChannelType:
        assert self.kind == "channel"
        return NotifyChannelType(self.type_value)

    @property
    def community_type(self) -> NotifyCommunityType:
        assert self.kind == "community"
        return NotifyCommunityType(self.type_value)


def _channel_name(t: NotifyChannelType) -> str:
    return Jsondb.options.channel_set_option[str(t.value)].zh_tw or str(t.name)


def _twitch_name(t: NotifyCommunityType) -> str:
    return "Twitch " + (Jsondb.options.twitch_notify_option[str(t.value)].zh_tw or str(t.name))


def _channel(t: NotifyChannelType, *, role: bool = False, message: bool = False, scheduled: bool = False) -> NotifySpec:
    return NotifySpec(f"channel:{t.value}", "channel", t.value, _channel_name(t), role, message, scheduled)


def _community(t: NotifyCommunityType, name: str, platform: PlatformType, *, message: bool) -> NotifySpec:
    return NotifySpec(f"community:{t.value}", "community", t.value, name, True, message, False, platform)


_C = NotifyChannelType
_M = NotifyCommunityType

CHANNEL_SPECS: tuple[NotifySpec, ...] = (
    _channel(_C.AllAnnouncements, role=True),
    _channel(_C.BotUpdates, role=True),
    _channel(_C.MajorQuakeNotifications, role=True),
    _channel(_C.SlightQuakeNotifications, role=True),
    _channel(_C.WeatherWarning, role=True),
    _channel(_C.WeatherForecast, scheduled=True),
    _channel(_C.ApexRotation, scheduled=True),
    _channel(_C.MemberJoin, message=True),
    _channel(_C.MemberLeave, message=True),
    _channel(_C.JoinLog),
    _channel(_C.LeaveLog),
    _channel(_C.VoiceLog),
)

COMMUNITY_SPECS: tuple[NotifySpec, ...] = (
    _community(_M.TwitchLive, _twitch_name(_M.TwitchLive), PlatformType.Twitch, message=True),
    _community(_M.TwitchVideo, _twitch_name(_M.TwitchVideo), PlatformType.Twitch, message=True),
    _community(_M.TwitchClip, _twitch_name(_M.TwitchClip), PlatformType.Twitch, message=True),
    _community(_M.Youtube, "YouTube", PlatformType.Google, message=True),
    _community(_M.TwitterTweet, "Twitter", PlatformType.Twitter, message=False),
)

_BY_KEY: dict[str, NotifySpec] = {s.key: s for s in (*CHANNEL_SPECS, *COMMUNITY_SPECS)}


def parse_key(key: str) -> NotifySpec:
    """字串種類鍵 → 規格。不是有效的種類鍵時拋 KeyError。"""
    return _BY_KEY[key]


def channel_spec(notify_type: NotifyChannelType | int) -> NotifySpec | None:
    """資料庫的頻道通知種類 → 規格；不在對照表（例如已廢棄的種類）回 None。"""
    return _BY_KEY.get(f"channel:{int(notify_type)}")


def community_spec(notify_type: NotifyCommunityType | int) -> NotifySpec | None:
    return _BY_KEY.get(f"community:{int(notify_type)}")


def field_names(spec: NotifySpec) -> list[str]:
    """該種類用得到的欄位名稱，順序固定。"""
    return ["channel_id", *(["role_id"] if spec.has_role else []), *(["message"] if spec.has_message else [])]


def message_problem(fields: Fields) -> tuple[str, str] | None:
    """自訂文字長度檢查，不需要 Discord 物件；超過回 `("message", 原因)`。"""
    message = fields.get("message")
    if isinstance(message, str) and len(message) > MESSAGE_MAX_LENGTH:
        return "message", f"自訂文字不能超過 {MESSAGE_MAX_LENGTH} 字"
    return None


def fields_problem(guild: discord.Guild, spec: NotifySpec, fields: Fields) -> tuple[str, str] | None:
    """依序檢查自訂文字長度、頻道、身分組，回第一個問題的 `(欄位, 原因)`，都有效回 None。

    讀 Discord 快取，必須在 bot 的事件迴圈上呼叫。
    """
    if (problem := message_problem(fields)) is not None:
        return problem
    channel_reason = channel_invalid_reason(guild, fields["channel_id"], spec.scheduled)  # pyright: ignore[reportArgumentType]
    if channel_reason is not None:
        return "channel_id", channel_reason
    role_id = fields.get("role_id")
    if role_id is not None and (role_reason := role_invalid_reason(guild, role_id)) is not None:  # pyright: ignore[reportArgumentType]
        return "role_id", role_reason
    return None
