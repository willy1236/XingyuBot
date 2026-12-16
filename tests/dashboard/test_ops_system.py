"""營運入口的系統部分：Discord bot、Twitch bot、匯流排與後台 DB 的狀態總覽。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.utils import nowtz
from starServer.dashboard import ops_system, twitch_control
from starServer.dashboard.twitch_control import BotStatus
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

STATUS = "/dashboard/ops/system/status"
STARTED = nowtz().replace(microsecond=0) - timedelta(hours=2)


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    c.headers["Origin"] = FRONTEND
    return c


@pytest.fixture
def env(monkeypatch):
    """假的 Discord bot、Twitch RPC 與匯流排，各測試可調整。"""
    state = SimpleNamespace(
        owners={int(USER_ID)},
        ready=True,
        latency=0.0426,
        guilds=[SimpleNamespace(chunked=True), SimpleNamespace(chunked=False), SimpleNamespace(chunked=False)],
        twitch=BotStatus(started_at=STARTED.isoformat(), rooms=4),
        bus=SimpleNamespace(state="up"),
    )

    class FakeBot:
        started_at = STARTED
        guilds = state.guilds

        async def is_owner(self, user):
            return user.id in state.owners

        def is_ready(self):
            return state.ready

        @property
        def latency(self):
            if isinstance(state.latency, Exception):
                raise state.latency
            return state.latency

    monkeypatch.setattr(sclient, "bot", FakeBot())

    async def bot_status():
        if isinstance(state.twitch, Exception):
            raise state.twitch
        return state.twitch

    monkeypatch.setattr(twitch_control, "bot_status", bot_status)
    monkeypatch.setattr(ops_system, "get_bus", lambda: state.bus)
    return state


def test_non_owner_is_forbidden(repo, env):
    env.owners.clear()
    r = client_for(make_session(repo)).get(STATUS)
    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


# ---- 排程任務 ----

JOBS = "/dashboard/ops/system/jobs"


def test_jobs_owner_only(repo, env):
    env.owners.clear()
    r = client_for(make_session(repo)).get(JOBS)
    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
