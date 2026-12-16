"""網站個人區的連結率統計與連結入口點擊（T-10）：假 auth server，真實 PostgreSQL，交易結束後 rollback。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlmodel import select

from starlib import website_stats
from starlib.database import WebsiteWeeklyActivity
from tests.helpers.dashboard_auth import USER_ID

pytestmark = pytest.mark.usefixtures("dashboard_env")

TW = timezone(timedelta(hours=8))
# 2026-11-18 是週三，該週的週一是 11-16
MON = date(2026, 11, 16)
LAST = MON - timedelta(weeks=1)
DID = int(USER_ID)


@pytest.fixture
def now(monkeypatch):
    state = {"value": datetime(2026, 11, 18, 12, 0, tzinfo=TW)}
    monkeypatch.setattr(website_stats, "nowtz", lambda: state["value"])
    return state


def _rows(repo):
    return {(r.week_start, r.discord_id): r.linked for r in repo.session.exec(select(WebsiteWeeklyActivity)).all()}


class TestRecord:
    def test_two_days_same_week_one_account(self, now, repo):
        website_stats.record_activity(DID)
        now["value"] = datetime(2026, 11, 20, 9, 0, tzinfo=TW)
        website_stats.record_activity(DID)
        assert _rows(repo) == {(MON, DID): None}


class TestSessionRelease:
    @pytest.mark.parametrize("pending", [False])
    def test_session_released_after_settle(self, now, repo, dashboard_env, monkeypatch, pending):
        calls = []
        monkeypatch.setattr(repo, "release_session", lambda: calls.append(1))
        if pending:
            repo.record_website_activity(LAST, 1)
        asyncio.run(website_stats.settle_weeks())
        assert calls  # 沒有待結算列時也要釋放讀取開的交易

    def test_session_released_when_error(self, now, repo, dashboard_env, monkeypatch):
        calls = []
        monkeypatch.setattr(repo, "release_session", lambda: calls.append(1))
        repo.record_website_activity(LAST, 1)
        dashboard_env.directory.unavailable = False

        async def boom(discord_id):
            raise RuntimeError("boom")

        monkeypatch.setattr(dashboard_env.directory, "find_by_discord", boom)
        with pytest.raises(RuntimeError):
            asyncio.run(website_stats.settle_weeks())
        assert calls
