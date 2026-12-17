"""starDiscord/ticket_lobby.py 的開單流程與開單用的 repository 方法（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest

from starDiscord import ticket_lobby
from starDiscord.ticket_lobby import TicketOpenError, open_ticket
from starlib import sclient
from starlib.database import TicketChannel, TicketChannelLobby

GUILD_ID = 8_800_000_000_000_101
LOBBY_A, LOBBY_B = 8_800_000_000_000_111, 8_800_000_000_000_112
CATEGORY = 8_800_000_000_000_121
MESSAGE_A, MESSAGE_B = 8_800_000_000_000_131, 8_800_000_000_000_132
ROLE_MANAGER, ROLE_OTHER, ROLE_CATEGORY = 8_800_000_000_000_151, 8_800_000_000_000_152, 8_800_000_000_000_153
USER_1, USER_2, USER_3 = 8_800_000_000_000_161, 8_800_000_000_000_162, 8_800_000_000_000_163
CREATED = datetime(2026, 1, 1, tzinfo=UTC)

OPEN = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)


def http_error(status=500):
    return discord.HTTPException(SimpleNamespace(status=status, reason="boom"), "boom")


def not_found():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")


class Target:
    """可當覆寫鍵的身分組或成員。"""

    def __init__(self, tid: int, name: str = "x"):
        self.id = tid
        self.name = name
        self.mention = f"<@{tid}>"

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return isinstance(other, Target) and other.id == self.id

    def __str__(self):
        return self.name


class FakeMessage:
    def __init__(self, mid: int):
        self.id = mid
        self.pinned = False
        self.fail_pin = False

    async def pin(self):
        if self.fail_pin:
            raise http_error(403)
        self.pinned = True


class FakeTicketChannel:
    def __init__(self, guild: FakeGuild, cid: int, name: str, kwargs: dict):
        self.guild = guild
        self.id = cid
        self.name = name
        self.kwargs = kwargs
        self.mention = f"<#{cid}>"
        self.sent: list[tuple[str, dict]] = []
        self.deleted = False
        self.message: FakeMessage | None = None

    async def send(self, content=None, **kwargs):
        if self.guild.fail_send:
            raise http_error(403)
        self.sent.append((content, kwargs))
        self.message = FakeMessage(self.id + 1)
        self.message.fail_pin = self.guild.fail_pin
        return self.message

    async def delete(self, *, reason=None):
        self.deleted = True
        self.guild.channels.pop(self.id, None)


class FakeCategory:
    type = discord.ChannelType.category

    def __init__(self, guild: FakeGuild):
        self.guild = guild
        self.id = CATEGORY
        self.overwrites = {guild.roles[ROLE_CATEGORY]: discord.PermissionOverwrite(view_channel=True)}

    async def create_text_channel(self, *, name, **kwargs):
        if self.guild.fail_create:
            raise http_error(403)
        # 讓同時按下的流程有機會交錯
        for _ in range(3):
            await asyncio.sleep(0)
        self.guild.next_id += 10
        channel = FakeTicketChannel(self.guild, self.guild.next_id, name, kwargs)
        self.guild.channels[channel.id] = channel
        self.guild.created.append(channel)
        return channel


class FakeLobbyChannel:
    type = discord.ChannelType.text

    def __init__(self, cid: int, message_id: int):
        self.id = cid
        self.message_ids = {message_id}

    async def fetch_message(self, mid: int):
        if mid not in self.message_ids:
            raise not_found()
        return SimpleNamespace(id=mid)


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.roles = {r: Target(r) for r in (ROLE_MANAGER, ROLE_OTHER, ROLE_CATEGORY)}
        self.default_role = Target(GUILD_ID, "@everyone")
        self.me = Target(1, "bot")
        self.category = FakeCategory(self)
        self.channels: dict[int, object] = {
            CATEGORY: self.category,
            LOBBY_A: FakeLobbyChannel(LOBBY_A, MESSAGE_A),
            LOBBY_B: FakeLobbyChannel(LOBBY_B, MESSAGE_B),
        }
        self.created: list[FakeTicketChannel] = []
        self.next_id = 8_800_000_000_001_000
        self.fail_create = False
        self.fail_send = False
        self.fail_pin = False

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_role(self, rid):
        return self.roles.get(rid)


@pytest.fixture
def env(repo, monkeypatch):
    monkeypatch.setattr(ticket_lobby, "sqldb", repo)
    # 鎖綁定第一次等待時的事件迴圈；每個測試用自己的迴圈
    monkeypatch.setattr(ticket_lobby, "_locks", {})
    monkeypatch.setattr(sclient, "bot", SimpleNamespace(add_view=lambda *a, **k: None))
    return SimpleNamespace(guild=FakeGuild(), repo=repo)


def add_lobby(env, channel_id=LOBBY_A, message_id=MESSAGE_A, managers=(ROLE_MANAGER,), **kw):
    env.repo.merge(
        TicketChannelLobby(
            channel_id=channel_id,
            category_id=1,
            guild_id=GUILD_ID,
            message_id=message_id,
            ticket_category_id=CATEGORY,
            **{"name_prefix": "report", **kw},
        )
    )
    env.repo.set_lobby_manager_roles(channel_id, list(managers))


def add_ticket(env, cid, creator, *, lobby=LOBBY_A, closed=False, in_discord=True):
    env.repo.merge(
        TicketChannel(
            channel_id=cid,
            guild_id=GUILD_ID,
            creator_id=creator,
            created_at=CREATED,
            closed_at=CREATED if closed else None,
            closer_id=USER_3 if closed else None,
            lobby_channel_id=lobby,
        )
    )
    if in_discord:
        env.guild.channels[cid] = SimpleNamespace(id=cid)


def user(uid):
    return Target(uid, f"user{uid}")


def open_(env, uid, lobby=LOBBY_A):
    return asyncio.run(open_ticket(env.guild, lobby, user(uid)))


def refused(env, uid, lobby=LOBBY_A) -> TicketOpenError:
    with pytest.raises(TicketOpenError) as e:
        open_(env, uid, lobby)
    return e.value


def records(env, lobby=LOBBY_A):
    return env.repo.list_lobby_ticket_channels(lobby)


# ====== 命名與流水號 ======


def test_numbers_increase_per_lobby_and_are_not_reused(env):
    add_lobby(env, one_per_user=False)
    add_lobby(env, LOBBY_B, MESSAGE_B, name_prefix="appeal")
    first = open_(env, USER_1)
    # 手動刪除第一張後，號碼不回收
    env.guild.channels.pop(first.id)
    assert open_(env, USER_1).name == "report-0002"
    assert open_(env, USER_2).name == "report-0003"
    assert open_(env, USER_1, LOBBY_B).name == "appeal-0001"


# ====== 可見範圍 ======


def test_overwrites_use_each_lobby_own_managers(env):
    add_lobby(env, managers=(ROLE_MANAGER,))
    add_lobby(env, LOBBY_B, MESSAGE_B, managers=(ROLE_OTHER,))
    ow = open_(env, USER_1, LOBBY_B).kwargs["overwrites"]
    assert ow[env.guild.roles[ROLE_OTHER]] == OPEN
    assert env.guild.roles[ROLE_MANAGER] not in ow


# ====== 每人一張 ======


# ====== 上限 ======


def test_max_open_counts_locked_and_frees_after_delete(env):
    add_lobby(env, max_open=2)
    add_ticket(env, 8_800_000_000_000_501, USER_1, closed=True)
    add_ticket(env, 8_800_000_000_000_502, USER_2)
    assert refused(env, USER_3).code == "full"
    # 刪除一張（Discord 上手動刪除）後可開，舊紀錄同時清掉
    env.guild.channels.pop(8_800_000_000_000_502)
    channel = open_(env, USER_3)
    assert sorted(r.channel_id for r in records(env)) == sorted([8_800_000_000_000_501, channel.id])


def test_concurrent_presses_open_only_up_to_limit(env):
    add_lobby(env, max_open=1, one_per_user=False)

    async def both():
        return await asyncio.gather(
            open_ticket(env.guild, LOBBY_A, user(USER_1)),
            open_ticket(env.guild, LOBBY_A, user(USER_2)),
            return_exceptions=True,
        )

    results = asyncio.run(both())
    opened = [r for r in results if not isinstance(r, Exception)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(opened) == 1
    assert [e.code for e in errors] == ["full"]
    assert len(env.guild.created) == 1
    assert len(records(env)) == 1


# ====== 已移除、失效的大廳 ======


def test_unknown_lobby_or_other_guild_cannot_open(env):
    assert refused(env, USER_1).code == "lobby_removed"
    env.repo.merge(
        TicketChannelLobby(
            channel_id=LOBBY_A, category_id=1, guild_id=GUILD_ID + 1, message_id=MESSAGE_A, ticket_category_id=CATEGORY
        )
    )
    assert refused(env, USER_1).code == "lobby_removed"


# ====== Discord 失敗 ======


def test_db_failure_deletes_channel(env, monkeypatch):
    add_lobby(env)

    def boom(_):
        raise RuntimeError("db down")

    monkeypatch.setattr(env.repo, "merge", boom)
    assert refused(env, USER_1).code == "save_failed"
    assert env.guild.created[0].deleted


# ====== 按鈕 ======


# ====== repository ======
