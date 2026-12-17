"""假的 Discord：bot 與一個伺服器。介面只做到後台第一批情境用得到的部分，其他呼叫會以 AttributeError 在情境裡露出來。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import discord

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
ROLE_MEMBER = 9100000000000301

#: 第二個伺服器：bot 在裡面，但 USER 不是成員
OTHER_GUILD_ID = 9100000000001001
OTHER_GUILD_NAME = "E2E 別的伺服器"
OTHER_MEMBER = 9100000000001102
OTHER_CHANNEL = 9100000000001201

#: bot owner：不在任何伺服器內，`FakeBot.is_owner` 只認這個 ID
BOT_OWNER = 9100000000000501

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

EVERYTHING = discord.Permissions.all()


class FakeMember:
    def __init__(self, uid: int, name: str, *, bot: bool = False, permissions: int = 0):
        self.id = uid
        self.name = name
        self.display_name = name
        self.is_bot = bot
        self.guild_permissions = discord.Permissions(permissions)
        self.display_avatar = SimpleNamespace(url=f"https://cdn.example.test/{uid}.png")


class FakeChannel:
    def __init__(self, cid: int, name: str, type=discord.ChannelType.text, position: int = 0):
        self.id, self.name, self.type, self.position = cid, name, type, position
        self.category = None
        self.sent: list[dict] = []

    def permissions_for(self, member):
        return EVERYTHING

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=9100000000009000 + len(self.sent), delete=_noop)


async def _noop():
    return None


def _role(rid: int, name: str, position: int, *, default: bool = False):
    return SimpleNamespace(
        id=rid,
        name=name,
        position=position,
        managed=False,
        mentionable=True,
        color=SimpleNamespace(value=0x3366CC),
        is_default=lambda: default,
        mention=f"<@&{rid}>",
    )


class FakeGuild:
    """預設的伺服器：使用者（USER）是管理員；FRIEND 在語音排行上但沒有任何權限，STRANGER 不在伺服器內。"""

    def __init__(self, gid: int = GUILD_ID, name: str = GUILD_NAME, members=None, channels=None):
        self.id = gid
        self.name = name
        self.icon = None
        self.owner_id = 1
        self.unavailable = False
        self.me = FakeMember(BOT_ID, "星羽", bot=True, permissions=ADMIN)
        if members is None:
            members = [
                FakeMember(USER, "Some One", permissions=ADMIN),
                FakeMember(FRIEND, "Friend"),
                *(
                    FakeMember(uid, f"只有 {key}", permissions=bits)
                    for key, (uid, bits) in SINGLE_PERMISSION_MEMBERS.items()
                ),
            ]
        self.members = {m.id: m for m in members}
        self.channels = channels or [
            FakeChannel(CHANNEL_GENERAL, "一般", position=1),
            FakeChannel(CHANNEL_ANNOUNCE, "公告", discord.ChannelType.news, position=2),
        ]
        self.roles = [_role(gid, "@everyone", 0, default=True), _role(ROLE_MEMBER, "成員", 1)]

    @classmethod
    def other(cls) -> FakeGuild:
        """USER 不是成員的伺服器。"""
        return cls(
            OTHER_GUILD_ID,
            OTHER_GUILD_NAME,
            members=[FakeMember(OTHER_MEMBER, "Other One", permissions=ADMIN)],
            channels=[FakeChannel(OTHER_CHANNEL, "別處", position=1)],
        )

    @property
    def text_channels(self):
        return list(self.channels)

    def get_member(self, uid: int):
        return self.members.get(uid)

    def get_channel(self, cid: int):
        return next((c for c in self.channels if c.id == cid), None)

    def get_channel_or_thread(self, cid: int):
        return next((c for c in self.channels if c.id == cid), None)

    def get_role(self, rid: int):
        return next((r for r in self.roles if r.id == rid), None)


class FakeBot:
    """`submit` 在自己的 event loop 執行緒跑 coroutine，行為同 `starDiscord/bot.py` 的 DiscordBot.submit。"""

    def __init__(self, *guilds: FakeGuild):
        self.guilds = list(guilds)
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="e2e-fake-bot", daemon=True)
        self._thread.start()

    def is_ready(self) -> bool:
        return True

    def get_guild(self, gid: int):
        return next((g for g in self.guilds if g.id == gid), None)

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def get_user(self, uid: int):
        for guild in self.guilds:
            if (member := guild.get_member(uid)) is not None:
                return SimpleNamespace(global_name=member.name, name=member.name, avatar=None)
        return None

    async def is_owner(self, user) -> bool:
        return user.id == BOT_OWNER

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)
