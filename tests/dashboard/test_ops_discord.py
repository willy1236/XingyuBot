"""營運入口的 Discord 部分：目前所在的伺服器、每日人數、加入離開紀錄（真實 PostgreSQL，測完 rollback）。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import GuildMembershipEvent, UsersCountRecord
from starlib.utils import nowtz
from starServer.dashboard import ops_discord
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

BASE = "/dashboard/ops/discord"
NOW = nowtz().replace(microsecond=0)


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


def fake_guild(guild_id: int, joined_days_ago: int | None):
    joined_at = None if joined_days_ago is None else NOW - timedelta(days=joined_days_ago)
    return SimpleNamespace(
        id=guild_id,
        name=f"g{guild_id}",
        icon=None,
        member_count=7,
        me=SimpleNamespace(joined_at=joined_at),
        owner_id=500 + guild_id,
        owner=None,
    )


@pytest.fixture
def bot(monkeypatch, repo):
    monkeypatch.setattr(ops_discord, "sqldb", repo)
    state = SimpleNamespace(owners={int(USER_ID)}, ready=True, guilds=[], users=[1, 2, 3])

    async def is_owner(user):
        return user.id in state.owners

    fake = SimpleNamespace(is_owner=is_owner, is_ready=lambda: state.ready, guilds=state.guilds, users=state.users)
    monkeypatch.setattr(sclient, "bot", fake)
    repo.session.query(GuildMembershipEvent).delete()
    repo.session.query(UsersCountRecord).delete()
    repo.session.flush()
    return state


@pytest.fixture
def owner(repo, bot) -> TestClient:
    return client_for(make_session(repo))


@pytest.mark.parametrize("path", [BASE, f"{BASE}/events"])
def test_non_owner_is_forbidden(repo, bot, path):
    bot.owners.clear()
    r = client_for(make_session(repo)).get(path)
    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
