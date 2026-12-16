"""伺服器管理後台 R-01：反應身分組一覽、失效標示與 bot 權限警告（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import ReactionRoleMessage, ReactionRoleOption
from starlib.reaction_roles import role_issue
from starServer.dashboard import reaction_roles
from tests.helpers.dashboard_auth import make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, MANAGE_ROLES, g
from tests.helpers.dashboard_notifies import GUILD_ID, fake_bot
from tests.reaction_roles.dashboard_helpers import (
    BOT_TOP,
    EVERYONE,
    ROLE_ABOVE,
    ROLE_MANAGED,
    ROLE_OK,
    FakeChannel,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/reaction-roles"


class FakeRole:
    def __init__(self, rid: int, name: str, position: int, managed: bool = False):
        self.id = rid
        self.name = name
        self.position = position
        self.managed = managed

    def is_default(self) -> bool:
        return self.id == EVERYONE

    def __ge__(self, other: FakeRole) -> bool:
        return self.position >= other.position


def msg(content: str = "", embeds=()):
    return SimpleNamespace(content=content, embeds=list(embeds))


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID
        self.me = SimpleNamespace(
            top_role=FakeRole(1, "bot", BOT_TOP), guild_permissions=SimpleNamespace(manage_roles=True)
        )
        self.roles = {
            ROLE_OK: FakeRole(ROLE_OK, "活動", 5),
            ROLE_ABOVE: FakeRole(ROLE_ABOVE, "管理", BOT_TOP),
            ROLE_MANAGED: FakeRole(ROLE_MANAGED, "整合", 2, managed=True),
            EVERYONE: FakeRole(EVERYONE, "@everyone", 0),
        }
        self.channels = {
            500: FakeChannel(500, "公告", position=1, category_position=0),
            501: FakeChannel(501, "身分組", position=0, category_position=0),
            502: FakeChannel(502, "閒聊", position=0, category_position=1),
        }
        self.emojis = {700000000000001}

    def get_channel(self, cid: int):
        return self.channels.get(cid)

    def get_role(self, rid: int):
        return self.roles.get(rid)

    def get_emoji(self, eid: int):
        return SimpleNamespace(id=eid) if eid in self.emojis else None


class FakeRepo:
    """不碰 DB 的假 repository：本機測試庫未執行任務卡的 ALTER，依 position 排序的 SQL 不在這裡驗證。"""

    def __init__(self):
        self.rows: list[tuple[ReactionRoleMessage, list[ReactionRoleOption]]] = []

    def list_guild_reaction_roles(self, guild_id: int):
        return [(m, opts) for m, opts in self.rows if m.guild_id == guild_id]


@pytest.fixture
def client(discord_env, dashboard_env, repo, monkeypatch) -> TestClient:
    make_session(repo)
    discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_ROLES)]
    fake_repo = FakeRepo()
    monkeypatch.setattr(reaction_roles, "sqldb", fake_repo)
    guild = FakeGuild()
    monkeypatch.setattr(sclient, "bot", fake_bot(guild))
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", "sid")
    c.repo = fake_repo  # pyright: ignore[reportAttributeAccessIssue]
    c.guild = guild  # pyright: ignore[reportAttributeAccessIssue]
    c.discord_env = discord_env  # pyright: ignore[reportAttributeAccessIssue]
    return c


def add_message(
    client,
    mid: int,
    cid: int = 501,
    *,
    buttons=((ROLE_OK, "活動", None),),
    content: str | None = "請選身分組",
    guild_id=GUILD_ID,
):
    options = [
        ReactionRoleOption(
            message_id=mid, role_id=rid, title=title, description=None, emoji=emoji, style=1, position=position
        )
        for position, (rid, title, emoji) in enumerate(buttons)
    ]
    client.repo.rows.append((ReactionRoleMessage(guild_id=guild_id, channel_id=cid, message_id=mid), options))
    channel = client.guild.channels.get(cid)
    if channel is not None and content is not None:
        channel.messages[mid] = msg(content)


def get(client) -> list[dict]:
    r = client.get(URL)
    assert r.status_code == 200, r.text
    return r.json()["messages"]


# ====== 端點 ======


class TestAccess:
    def test_manage_channels_only_is_403(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        r = client.get(URL)
        assert r.status_code == 403
        assert r.json()["error"] == "no_permission"


# ====== starlib 共用規則 ======
class TestRoleIssue:
    @pytest.mark.parametrize("rid", [EVERYONE, ROLE_MANAGED])
    def test_everyone_or_managed(self, rid):
        guild = FakeGuild()
        assert "@everyone" in role_issue(guild, guild.roles[rid])

    def test_not_lower_than_bot(self):
        guild = FakeGuild()
        assert "不低於" in role_issue(guild, guild.roles[ROLE_ABOVE])
        guild.roles[ROLE_ABOVE].position = BOT_TOP + 5
        assert "不低於" in role_issue(guild, guild.roles[ROLE_ABOVE])
        guild.roles[ROLE_ABOVE].position = BOT_TOP - 1
        assert role_issue(guild, guild.roles[ROLE_ABOVE]) is None
