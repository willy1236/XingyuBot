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
from starlib.database import AIBlockedUser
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


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/guilds"),
        ("put", f"/guilds/{GUILD}"),
        ("get", f"/guilds/{GUILD}/channels"),
        ("put", f"/guilds/{GUILD}/channels/{TEXT}"),
        ("get", "/blocks"),
        ("put", f"/blocks/{USER}"),
        ("delete", f"/blocks/{USER}"),
    ],
)
def test_non_owner_is_forbidden_before_id_parsing(repo, bot, method, path):
    bot.owners.clear()
    r = client_for(make_session(repo)).request(method.upper(), BASE + path, json={"enabled": True})
    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


@pytest.mark.parametrize("bad", ["abc", "0", "-1", str(2**64), "1" * 40])
def test_malformed_ids_are_400(owner, bad):
    for method, path in [
        ("PUT", f"/guilds/{bad}"),
        ("GET", f"/guilds/{bad}/channels"),
        ("PUT", f"/guilds/{GUILD}/channels/{bad}"),
        ("PUT", f"/blocks/{bad}"),
        ("DELETE", f"/blocks/{bad}"),
    ]:
        r = owner.request(method, BASE + path, json={"enabled": True})
        assert (r.status_code, r.json()["error"]) == (400, "invalid_id"), (method, path)


def test_guilds_sorted_with_disabled_channels(owner):
    access.set_guild_enabled(GUILD, True)
    access.set_channel_enabled(GUILD, FORUM, False)
    guilds = owner.get(f"{BASE}/guilds").json()["guilds"]
    assert [g["name"] for g in guilds] == ["乙", "甲"], "依名稱排序"
    by_id = {g["id"]: g for g in guilds}
    assert by_id[str(GUILD)] == {
        "id": str(GUILD),
        "name": "乙",
        "icon_url": None,
        "enabled": True,
        "disabled_channels": [{"id": str(FORUM), "name": "論壇", "type": "forum", "enabled": False}],
    }
    assert by_id[str(GUILD + 1)]["enabled"] is False


def test_bot_not_ready_is_503(owner, bot):
    bot.ready = False
    for method, path in [("GET", "/guilds"), ("PUT", f"/guilds/{GUILD}"), ("GET", f"/guilds/{GUILD}/channels")]:
        r = owner.request(method, BASE + path, json={"enabled": True})
        assert (r.status_code, r.json()["error"]) == (503, "bot_unavailable")


def test_set_guild_takes_effect_immediately(owner):
    r = owner.put(f"{BASE}/guilds/{GUILD}", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert access.guild_enabled(GUILD)
    owner.put(f"{BASE}/guilds/{GUILD}", json={"enabled": False})
    assert not access.guild_enabled(GUILD)


def test_set_guild_not_in_guild_is_404(owner):
    r = owner.put(f"{BASE}/guilds/{GUILD + 9}", json={"enabled": True})
    assert (r.status_code, r.json()["error"]) == (404, "bot_not_in_guild")
    assert not access.guild_enabled(GUILD + 9)


def test_body_without_enabled_is_400(owner):
    r = owner.put(f"{BASE}/guilds/{GUILD}", json={})
    assert r.status_code == 400


def test_channel_list_has_selectable_types_only(owner):
    channels = owner.get(f"{BASE}/guilds/{GUILD}/channels").json()["channels"]
    assert [(c["id"], c["type"], c["enabled"]) for c in channels] == [
        (str(TEXT), "text", True),
        (str(VOICE), "voice", True),
        (str(STAGE), "stage", True),
        (str(FORUM), "forum", True),
    ]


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


@pytest.mark.parametrize("cid", [CATEGORY, TEXT + 100])
def test_set_unknown_or_unselectable_channel_is_404(owner, cid):
    r = owner.put(f"{BASE}/guilds/{GUILD}/channels/{cid}", json={"enabled": False})
    assert (r.status_code, r.json()["error"]) == (404, "channel_not_found")
    assert access.channel_enabled(cid)


def test_channel_of_other_guild_is_404(owner, bot):
    bot.guilds[1].get_channel = lambda cid: None
    r = owner.put(f"{BASE}/guilds/{GUILD + 1}/channels/{TEXT}", json={"enabled": False})
    assert (r.status_code, r.json()["error"]) == (404, "channel_not_found")


def test_block_update_note_keeps_blocked_at_and_unblock(owner, repo):
    first = owner.put(f"{BASE}/blocks/{USER}", json={"note": " 洗版 "}).json()
    assert (first["id"], first["name"], first["note"]) == (str(USER), "小明", "洗版")
    assert access.user_blocked(USER)
    second = owner.put(f"{BASE}/blocks/{USER}", json={"note": ""}).json()
    assert (second["note"], second["blocked_at"]) == (None, first["blocked_at"])

    unknown = USER + 1
    owner.put(f"{BASE}/blocks/{unknown}", json={})
    blocks = owner.get(f"{BASE}/blocks").json()["blocks"]
    assert {b["id"]: b["name"] for b in blocks} == {str(USER): "小明", str(unknown): None}

    assert owner.delete(f"{BASE}/blocks/{USER}").status_code == 204
    assert owner.delete(f"{BASE}/blocks/{USER}").status_code == 204, "未封鎖也回 204"
    assert not access.user_blocked(USER)
    assert repo.session.get(AIBlockedUser, USER) is None


def test_block_note_too_long_is_400(owner):
    r = owner.put(f"{BASE}/blocks/{USER}", json={"note": "字" * 201})
    assert r.status_code == 400
    assert r.json() == {"error": "invalid_field", "field": "note", "reason": "備註不可超過 200 字"}
    assert not access.user_blocked(USER)
    assert owner.put(f"{BASE}/blocks/{USER}", json={"note": "字" * 200}).status_code == 200


def test_blocks_list_names_null_when_bot_not_ready(owner, bot):
    owner.put(f"{BASE}/blocks/{USER}", json={})
    bot.ready = False
    r = owner.get(f"{BASE}/blocks")
    assert r.status_code == 200
    assert r.json()["blocks"][0]["name"] is None


def test_deleted_channel_leftover_row_is_not_listed(owner):
    access.set_channel_enabled(GUILD, TEXT + 100, False)
    guild = next(g for g in owner.get(f"{BASE}/guilds").json()["guilds"] if g["id"] == str(GUILD))
    assert guild["disabled_channels"] == []
