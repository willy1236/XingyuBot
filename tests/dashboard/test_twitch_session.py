"""後台 session 支援 Twitch 身分：require_session／require_any_session、/dashboard/me、登出與 login_method 推導（真實 PostgreSQL）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from starlib.database import DashboardSession
from starServer.dashboard.session import TwitchIdentity, create_session
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session, make_twitch_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

TWITCH = TwitchIdentity("777", "streamer", "Streamer", "https://static-cdn.jtvnw.net/777.png")


def client_for(session_id: str) -> TestClient:
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    c.cookies.set("dashboard_session", session_id)
    return c


def remaining(repo) -> set[str]:
    repo.session.expire_all()
    return {row.session_id for row in repo.session.exec(select(DashboardSession)).all()}


class TestTwitchOnlySession:
    def test_personal_overview_has_own_channel_only(self, repo):
        r = client_for(make_twitch_session(repo)).get("/dashboard/personal/overview")
        assert r.status_code == 200
        body = r.json()
        assert (body["account"], body["partial"], body["discords"]) == (None, False, [])
        assert [(c["id"], c["name"]) for c in body["channels"]] == [("777", "Streamer")]

    def test_not_recorded_as_website_activity(self, repo):
        from starlib.database import WebsiteWeeklyActivity

        client_for(make_twitch_session(repo)).get("/dashboard/me")
        assert not repo.session.exec(select(WebsiteWeeklyActivity)).all()


class TestLogout:
    def test_twitch_logout_removes_all_sessions_of_that_account(self, repo):
        make_twitch_session(repo, twitch_id="777", session_id="t1")
        make_twitch_session(repo, twitch_id="777", session_id="t2")
        make_twitch_session(repo, twitch_id="888", session_id="other-twitch")
        make_session(repo, session_id="discord")
        r = client_for("t1").post("/dashboard/logout", headers={"Origin": FRONTEND})
        assert r.status_code == 200
        assert remaining(repo) == {"other-twitch", "discord"}

    def test_discord_logout_leaves_twitch_sessions(self, repo):
        make_session(repo, session_id="d1")
        make_session(repo, session_id="d2")
        make_twitch_session(repo, session_id="t1")
        assert client_for("d1").post("/dashboard/logout", headers={"Origin": FRONTEND}).status_code == 200
        assert remaining(repo) == {"t1"}


class TestCreateSession:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"discord_user_id": None},  # 沒有任何身分
            {"discord_user_id": USER_ID, "twitch": TWITCH},  # Twitch 登入不帶 Discord
            {"discord_user_id": None, "twitch": TWITCH, "via_domalyze": True},
        ],
    )
    def test_invalid_identity_rejected(self, repo, kwargs):
        with pytest.raises(ValueError):
            create_session(name="n", avatar=None, **kwargs)


class TestIdentityConstraint:
    def test_row_without_any_identity_is_rejected(self, repo):
        row = DashboardSession(session_id="bad", discord_user_id=None, name="n")
        with pytest.raises(IntegrityError):
            with repo.session.begin_nested():
                repo.session.add(row)
                repo.session.flush()
