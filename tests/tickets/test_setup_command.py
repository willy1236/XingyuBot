"""P-05 `/ticket setup`：新增或修改大廳、只改有填的選項、衝突參數與欄位驗證（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from starDiscord import ticket_lobby
from starDiscord.cmds import moderation as cmd
from starlib import sclient

GUILD_ID = 8_800_000_000_005_001
LOBBY = 8_800_000_000_005_011
OTHER_TEXT = 8_800_000_000_005_013
NEW_LOBBY = 8_800_000_000_005_012
CATEGORY_TICKET = 8_800_000_000_005_021
CATEGORY_OWN = 8_800_000_000_005_022
CATEGORY_OTHER = 8_800_000_000_005_023
ROLE_1, ROLE_2, ROLE_3, ROLE_4, ROLE_5 = (8_800_000_000_005_051 + i for i in range(5))
ROLE_MANAGED = 8_800_000_000_005_061
OWN_EMOJI_ID = 8_800_000_000_005_072


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")


class FakeMessage:
    def __init__(self, mid: int, content: str | None = None):
        self.id = mid
        self.content = content
        self.embeds: list = []
        self.edits: list[dict] = []

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{GUILD_ID}/x/{self.id}"

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def delete(self, *, reason=None):
        pass


class FakeChannel:
    def __init__(self, cid: int, kind=discord.ChannelType.text, category_id: int | None = CATEGORY_OWN):
        self.id = cid
        self.type = kind
        self.category_id = category_id
        self.messages: dict[int, FakeMessage] = {}
        self.sent: list[dict] = []
        self.permission_calls: list[tuple[int, object]] = []
        self.fail_fetch: Exception | None = None
        self.fail_permissions = False
        self.perms = discord.Permissions.all()
        self.next_id = 8_800_000_000_005_900

    async def fetch_message(self, mid: int):
        if self.fail_fetch is not None:
            raise self.fail_fetch
        if mid not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return self.messages[mid]

    async def send(self, **kwargs):
        self.next_id += 1
        m = FakeMessage(self.next_id, kwargs.get("content"))
        self.messages[m.id] = m
        self.sent.append(kwargs)
        return m

    async def set_permissions(self, role, *, overwrite, reason=None):
        if self.fail_permissions:
            raise forbidden()
        self.permission_calls.append((role.id, overwrite))

    async def delete(self, *, reason=None):
        pass

    def permissions_for(self, _member):
        return self.perms


def role(rid: int, name: str = "role", *, default=False, managed=False):
    return SimpleNamespace(id=rid, name=name, managed=managed, is_default=lambda: default, mention=f"<@&{rid}>")


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.icon = None
        self.me = SimpleNamespace(id=1, display_avatar=SimpleNamespace(url="https://cdn/bot.png"))
        self.lobby = FakeChannel(LOBBY)
        self.other = FakeChannel(OTHER_TEXT)
        self.ticket_category = FakeChannel(CATEGORY_TICKET, kind=discord.ChannelType.category, category_id=None)
        self.own_category = FakeChannel(CATEGORY_OWN, kind=discord.ChannelType.category, category_id=None)
        self.other_category = FakeChannel(CATEGORY_OTHER, kind=discord.ChannelType.category, category_id=None)
        self.channels = {
            c.id: c for c in (self.lobby, self.other, self.ticket_category, self.own_category, self.other_category)
        }
        self.roles = {r: role(r, f"r{r % 100}") for r in (ROLE_1, ROLE_2, ROLE_3, ROLE_4, ROLE_5)}
        self.roles[GUILD_ID] = role(GUILD_ID, "@everyone", default=True)
        self.roles[ROLE_MANAGED] = role(ROLE_MANAGED, "bot role", managed=True)
        self.created: list[tuple[str, dict]] = []

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_emoji(self, eid):
        return object() if eid == OWN_EMOJI_ID else None

    async def create_text_channel(self, name, **kwargs):
        c = FakeChannel(NEW_LOBBY, category_id=kwargs["category"].id)
        self.channels[c.id] = c
        self.created.append((name, kwargs))
        return c


class FakeBot:
    def add_view(self, view, message_id=None):
        pass


@pytest.fixture
def env(repo, monkeypatch):
    monkeypatch.setattr(ticket_lobby, "sqldb", repo)
    monkeypatch.setattr(ticket_lobby, "_locks", {})
    monkeypatch.setattr(cmd.sclient, "sqldb", repo, raising=False)
    monkeypatch.setattr(sclient, "bot", FakeBot())
    guild = FakeGuild()
    ctx = MagicMock()
    ctx.guild = guild
    ctx.author = SimpleNamespace(id=7, name="管理員")
    ctx.defer = AsyncMock()
    ctx.respond = AsyncMock()
    return SimpleNamespace(repo=repo, guild=guild, ctx=ctx, cog=cmd.moderation(MagicMock()))


OPTIONS = (
    "channel",
    "new_channel_name",
    "new_channel_category",
    "ticket_category",
    "role1",
    "role2",
    "role3",
    "clear_roles",
    "prefix",
    "one_per_user",
    "max_open",
    "clear_max_open",
    "message_text",
    "button_label",
    "button_emoji",
)


def call(env, **kw):
    """以 Discord 送進來的值呼叫指令；沒填的選項是 None，兩個「清空」預設 False。"""
    unknown = set(kw) - set(OPTIONS)
    assert not unknown, unknown
    args = {name: None for name in OPTIONS} | {"clear_roles": False, "clear_max_open": False} | kw
    for key in ("role1", "role2", "role3"):
        if isinstance(args[key], int):
            args[key] = env.guild.roles[args[key]]
    asyncio.run(env.cog.ticket_setup.callback(env.cog, env.ctx, *(args[name] for name in OPTIONS)))
    return env.ctx.respond


def reply_text(respond) -> str:
    return respond.call_args.args[0]


def reply_fields(respond) -> dict[str, str]:
    return {f.name: f.value for f in respond.call_args.kwargs["embed"].fields}


def snap(env, cid=LOBBY) -> dict:
    return env.repo.get_ticket_lobby_snapshot(cid)


def assert_error(respond, *needles):
    text = reply_text(respond)
    assert text.startswith("錯誤")
    for needle in needles:
        assert needle in text
    assert respond.call_args.kwargs["ephemeral"] is True


class TestCreate:
    def test_existing_channel_with_roles_prefix_and_limit(self, env):
        respond = call(env, channel=env.guild.lobby, role1=ROLE_2, role2=ROLE_1, prefix="Bug Report", max_open=3)

        env.ctx.defer.assert_awaited_once_with(ephemeral=True)
        [kwargs] = env.guild.lobby.sent
        assert kwargs["embeds"][0].description == "點擊下方按鈕以建立私人頻道"
        assert kwargs["view"].children[0].custom_id == f"create_ticket_{LOBBY}"
        s = snap(env)
        assert s["manager_role_ids"] == sorted([ROLE_1, ROLE_2])
        assert (s["name_prefix"], s["max_open"], s["one_per_user"]) == ("bug-report", 3, True)
        # 私人頻道分類沒填時用大廳頻道所在的分類
        assert s["ticket_category_id"] == CATEGORY_OWN
        assert (s["button_label"], s["button_emoji"], s["removed_at"]) == (None, None, None)

        assert respond.call_args.kwargs["ephemeral"] is True
        fields = reply_fields(respond)
        assert respond.call_args.kwargs["embed"].author.name == "已新增私人頻道大廳"
        assert (fields["前綴"], fields["上限"], fields["每人一張"]) == ("bug-report", "3", "是")
        assert fields["開單按鈕"] == "建立私人頻道"
        assert "注意" not in fields


class TestValidation:
    @pytest.mark.parametrize(
        ("kw", "needle"),
        [
            ({"role1": GUILD_ID}, "@everyone"),
        ],
    )
    def test_invalid_values_save_nothing(self, env, kw, needle):
        if kw.get("ticket_category") == "ticket":
            kw = {**kw, "ticket_category": env.guild.ticket_category}
        else:
            kw = {"channel": env.guild.lobby, **kw}
        respond = call(env, **kw)
        assert_error(respond, needle)
        assert snap(env) is None
        assert env.guild.lobby.sent == [] and env.guild.created == []


class TestPermission:
    def _check(self, perms: discord.Permissions):
        [check] = [c for c in cmd.moderation.ticket_setup.checks if "has_guild_permissions" in c.__qualname__]
        return check(SimpleNamespace(guild=object(), author=SimpleNamespace(guild_permissions=perms)))

    def test_requires_guild_manage_channels(self):
        with pytest.raises(commands.MissingPermissions):
            self._check(discord.Permissions(manage_messages=True, manage_roles=True))
        assert self._check(discord.Permissions(manage_channels=True)) is True
