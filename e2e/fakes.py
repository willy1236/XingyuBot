"""假 Discord 的固定資料：兩個伺服器、成員與各自的權限。實際的 gateway 與 REST 見 e2e/fake_discord.py。"""

from __future__ import annotations

from dataclasses import dataclass, field

from tests.helpers.dashboard_setup import (
    ADMIN,
    BAN,
    KICK,
    MANAGE_CHANNELS,
    MANAGE_GUILD,
    MANAGE_MESSAGES,
    MANAGE_ROLES,
    MODERATE,
    USER_ID,
)

GUILD_ID = 9100000000000001
GUILD_NAME = "E2E 測試伺服器"
USER = int(USER_ID)
FRIEND = 9100000000000102
STRANGER = 9100000000000103
BOT_ID = 9100000000000100

CHANNEL_GENERAL = 9100000000000201
CHANNEL_ANNOUNCE = 9100000000000202
CHANNEL_VOICE = 9100000000000203
TICKET_CATEGORY = 9100000000000204
ROLE_MEMBER = 9100000000000301
ROLE_TICKET_MANAGER = 9100000000000302
FIRST_USE = 9100000000000104
TICKET_MANAGER = 9100000000000105

#: 第二個伺服器：bot 在裡面，但 USER 不是成員
OTHER_GUILD_ID = 9100000000001001
OTHER_GUILD_NAME = "E2E 別的伺服器"
OTHER_MEMBER = 9100000000001102
OTHER_CHANNEL = 9100000000001201
OTHER_CHANNEL_MOD_LOG = 9100000000001202
OTHER_VOICE_LOBBY = 9100000000001203
OTHER_VOICE_JAIL = 9100000000001204
ROLE_KEYWORD_EXEMPT = 9100000000001301
ROLE_KEYWORD_STRICT = 9100000000001302
ROLE_NICKNAME = 9100000000001303
ROLE_DIVIDER = 9100000000001304
ROLE_JAIL = 9100000000001305

#: bot 擁有者：e2e/runner.py 以 OWNER_IDS 設定這兩個帳號，都是主伺服器（OTHER_GUILD_ID）的成員，沒有任何伺服器權限
BOT_OWNER = 9100000000000099
OWNER_MEMBER_1 = BOT_OWNER
OWNER_MEMBER_2 = 9100000000000098
OWNER_IDS = (OWNER_MEMBER_1, OWNER_MEMBER_2)

#: GUILD_ID 裡「剛好只有一項權限」的成員，驗各區塊的權限不會互相通用
SINGLE_PERMISSION_MEMBERS = {
    "channels": (9100000000000401, MANAGE_CHANNELS),
    "messages": (9100000000000402, MANAGE_MESSAGES),
    "roles": (9100000000000403, MANAGE_ROLES),
    "guild": (9100000000000404, MANAGE_GUILD),
    "kick": (9100000000000405, KICK),
    "ban": (9100000000000406, BAN),
    "moderate": (9100000000000407, MODERATE),
}


@dataclass(frozen=True)
class MemberSpec:
    id: int
    name: str
    #: 這位成員的 guild 權限 bits（以一個專屬身分組表示）
    permissions: int = 0
    bot: bool = False
    roles: tuple[int, ...] = ()
    voice_channel_id: int | None = None


@dataclass(frozen=True)
class ChannelSpec:
    id: int
    name: str
    #: Discord channel type：0 文字、2 語音、4 分類、5 公告
    type: int = 0
    position: int = 0


@dataclass(frozen=True)
class GuildSpec:
    id: int
    name: str
    members: tuple[MemberSpec, ...]
    channels: tuple[ChannelSpec, ...]
    #: 伺服器擁有者；預設是不存在的人，所有權限都由身分組決定
    owner_id: int = 1
    #: 額外的無權限身分組：(id, 名稱)
    roles: tuple[tuple[int, str], ...] = field(default=())


def default_guilds() -> list[GuildSpec]:
    """USER 是第一個伺服器的管理員、不在第二個；FRIEND 沒有任何權限；STRANGER 不在任何伺服器。"""
    bot = MemberSpec(BOT_ID, "星羽", ADMIN, bot=True)
    return [
        GuildSpec(
            GUILD_ID,
            GUILD_NAME,
            (
                bot,
                MemberSpec(USER, "Some One", ADMIN),
                MemberSpec(FRIEND, "Friend"),
                MemberSpec(FIRST_USE, "First Use"),
                MemberSpec(TICKET_MANAGER, "Ticket Manager", roles=(ROLE_TICKET_MANAGER,)),
                *(MemberSpec(uid, f"只有 {key}", bits) for key, (uid, bits) in SINGLE_PERMISSION_MEMBERS.items()),
            ),
            (
                ChannelSpec(CHANNEL_GENERAL, "一般", 0, 1),
                ChannelSpec(CHANNEL_ANNOUNCE, "公告", 5, 2),
                ChannelSpec(CHANNEL_VOICE, "語音大廳", 2, 3),
                ChannelSpec(TICKET_CATEGORY, "票單分類", 4, 4),
            ),
            roles=((ROLE_MEMBER, "成員"), (ROLE_TICKET_MANAGER, "票單管理員")),
        ),
        GuildSpec(
            OTHER_GUILD_ID,
            OTHER_GUILD_NAME,
            (
                bot,
                MemberSpec(OTHER_MEMBER, "Other One", ADMIN),
                MemberSpec(OWNER_MEMBER_1, "Owner One"),
                MemberSpec(OWNER_MEMBER_2, "Owner Two"),
                MemberSpec(FRIEND, "Friend", voice_channel_id=OTHER_VOICE_LOBBY),
            ),
            (
                ChannelSpec(OTHER_CHANNEL, "別處", position=1),
                ChannelSpec(OTHER_CHANNEL_MOD_LOG, "管理紀錄", position=2),
                ChannelSpec(OTHER_VOICE_LOBBY, "語音大廳", type=2, position=3),
                ChannelSpec(OTHER_VOICE_JAIL, "懲戒語音", type=2, position=4),
            ),
            roles=(
                (ROLE_KEYWORD_EXEMPT, "關鍵字防制豁免"),
                (ROLE_KEYWORD_STRICT, "關鍵字防制嚴格"),
                (ROLE_NICKNAME, "暱稱身分組"),
                (ROLE_DIVIDER, "身分組分隔線"),
                (ROLE_JAIL, "懲戒身分組"),
            ),
        ),
    ]
