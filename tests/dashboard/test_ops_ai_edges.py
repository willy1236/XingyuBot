"""營運入口的 AI 部分：伺服器、頻道開關與封鎖的邊界情況（真實 PostgreSQL，測完 rollback）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.ai_chat import access
from starServer.dashboard import ops_ai
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/ai"
GUILD = 910000000000000001
TEXT, VOICE, STAGE, FORUM, CATEGORY = (920000000000000001 + i for i in range(5))
USER = 930000000000000001


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


def fake_channel(cid: int, name: str, type_: discord.ChannelType, position: int):
    return SimpleNamespace(id=cid, name=name, type=type_, position=position)


def fake_guild(gid: int, name: str):
    channels = [
        fake_channel(CATEGORY, "分類", discord.ChannelType.category, 0),
        fake_channel(TEXT, "聊天", discord.ChannelType.text, 1),
        fake_channel(VOICE, "語音", discord.ChannelType.voice, 2),
        fake_channel(STAGE, "舞台", discord.ChannelType.stage_voice, 3),
        fake_channel(FORUM, "論壇", discord.ChannelType.forum, 4),
    ]
    by_id = {c.id: c for c in channels}
    return SimpleNamespace(id=gid, name=name, icon=None, channels=channels, get_channel=by_id.get)


@pytest.fixture
def bot(monkeypatch, repo):
    monkeypatch.setattr(access, "sqldb", repo)
    monkeypatch.setattr(ops_ai, "sqldb", repo)
    for attr in ("_enabled_guilds", "_disabled_channels", "_blocked_users"):
        monkeypatch.setattr(access, attr, frozenset())
    pool = ThreadPoolExecutor(1)
    guilds = [fake_guild(GUILD, "乙"), fake_guild(GUILD + 1, "甲")]
    state = SimpleNamespace(owners={int(USER_ID)}, ready=True, guilds=guilds, users={USER: "小明"})

    async def is_owner(user):
        return user.id in state.owners

    fake = SimpleNamespace(
        is_owner=is_owner,
        is_ready=lambda: state.ready,
        guilds=state.guilds,
        get_guild=lambda gid: next((g for g in state.guilds if g.id == gid), None),
        get_user=lambda uid: SimpleNamespace(display_name=state.users[uid]) if uid in state.users else None,
        submit=lambda coro: pool.submit(asyncio.run, coro),
    )
    monkeypatch.setattr(sclient, "bot", fake)
    yield state
    pool.shutdown()


@pytest.fixture
def owner(repo, bot) -> TestClient:
    return client_for(make_session(repo))


def test_set_channel_toggles_and_is_idempotent(owner, repo):
    for _ in range(2):
        r = owner.put(f"{BASE}/guilds/{GUILD}/channels/{VOICE}", json={"enabled": False})
        assert r.json() == {"id": str(VOICE), "name": "語音", "type": "voice", "enabled": False}
    assert not access.channel_enabled(VOICE)
    assert access.channel_enabled(TEXT)
    access.load()
    assert not access.channel_enabled(VOICE), "load() 從 DB 讀回關閉的頻道"
    owner.put(f"{BASE}/guilds/{GUILD}/channels/{VOICE}", json={"enabled": True})
    assert access.channel_enabled(VOICE)


def test_channel_of_other_guild_is_404(owner, bot):
    bot.guilds[1].get_channel = lambda cid: None
    r = owner.put(f"{BASE}/guilds/{GUILD + 1}/channels/{TEXT}", json={"enabled": False})
    assert (r.status_code, r.json()["error"]) == (404, "channel_not_found")
