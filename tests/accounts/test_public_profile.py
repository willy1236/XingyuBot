"""公開設定 /dashboard/personal/public 與公開頁 /dashboard/public/{username}（假 auth server，真實 PostgreSQL）。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import Poll, PollOption, UserBet, UserPoll
from starlib.utils import nowtz
from starServer.dashboard import personal, public_profile
from tests.helpers.accounts import OTHER_ID, account
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

OWN = int(USER_ID)
OTHER = int(OTHER_ID)
NOW = nowtz().replace(microsecond=0)
ACCOUNT_ID = uuid4()
HEADERS = {"Origin": FRONTEND}
#: 兩個 Discord 依 ID 由小到大，對應「帳號一」「帳號二」
FIRST, SECOND = sorted((OWN, OTHER))


@pytest.fixture
def client(repo, dashboard_env, monkeypatch) -> TestClient:
    monkeypatch.setattr(public_profile, "sqldb", repo)
    monkeypatch.setattr(personal, "sqldb", repo)
    monkeypatch.setattr(sclient, "bot", None)
    dashboard_env.directory.accounts[OWN] = account(ACCOUNT_ID, (OTHER, OWN))
    c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
    make_session(repo)
    c.cookies.set("dashboard_session", "sid")
    return c


@pytest.fixture
def visitor(client) -> TestClient:
    """沒有 cookie 的訪客"""
    return TestClient(client.app, base_url="https://testserver", follow_redirects=False)


def set_profile(repo, enabled=True, sections=()):
    repo.save_public_profile(ACCOUNT_ID, enabled, list(sections))


def put_settings(client, enabled=True, sections=()):
    return client.put(
        "/dashboard/personal/public", json={"enabled": enabled, "sections": list(sections)}, headers=HEADERS
    )


def get_public(visitor, name="willy"):
    return visitor.get(f"/dashboard/public/{name}")


class TestSettings:
    @pytest.mark.parametrize("section", ["warnings"])
    def test_unknown_or_forbidden_section(self, client, section):
        res = put_settings(client, True, [section])
        assert (res.status_code, res.json()) == (400, {"error": "invalid_request"})

    def test_put_requires_session(self, client):
        client.cookies.clear()
        assert put_settings(client, True, []).status_code == 401


class TestPublicPage:
    def test_not_enabled_is_404(self, client, visitor):
        res = get_public(visitor)
        assert (res.status_code, res.json()) == (404, {"error": "not_found"})

    def test_unknown_username_same_as_disabled(self, client, visitor):
        assert get_public(visitor, "nobody").json() == {"error": "not_found"}

    def test_only_points_no_ids_or_other_fields(self, client, visitor, repo):
        set_profile(repo, sections=["points"])
        body = get_public(visitor).json()
        assert body["sections"] == ["points"]
        assert body["playlists"] is None
        assert [sorted(d) for d in body["discords"]] == [["label", "points"], ["label", "points"]]
        text = str(body)
        assert str(OWN) not in text and str(OTHER) not in text and str(ACCOUNT_ID) not in text

    def test_participation_counts_only(self, client, visitor, repo):
        poll = Poll(guild_id=1, title="秘密標題", created_user=OWN, created_at=NOW, is_on=True)
        repo.session.add(poll)
        repo.session.flush()
        repo.session.add_all(
            [
                PollOption(poll_id=poll.poll_id, option_id=1, option_name="秘密選項一"),
                PollOption(poll_id=poll.poll_id, option_id=2, option_name="秘密選項二"),
                UserPoll(poll_id=poll.poll_id, discord_id=OWN, vote_option=1, vote_at=NOW),
                UserPoll(poll_id=poll.poll_id, discord_id=OWN, vote_option=2, vote_at=NOW),
                UserBet(discord_id=OWN, bet_id=1, bet_option=1, bet_amount=777, bet_at=NOW),
                UserBet(discord_id=OWN, bet_id=2, bet_option=2, bet_amount=888, bet_at=NOW),
            ]
        )
        repo.session.commit()
        set_profile(repo, sections=["participation"])
        res = get_public(visitor)
        mine = {"polls": 1, "bets": 2, "giveaways": 0}
        empty = {"polls": 0, "bets": 0, "giveaways": 0}
        expected = {FIRST: mine if FIRST == OWN else empty, SECOND: mine if SECOND == OWN else empty}
        assert [d["participation"] for d in res.json()["discords"]] == [expected[FIRST], expected[SECOND]]
        for secret in ("秘密", "777", "888"):
            assert secret not in res.text

    def test_discord_names_hidden_unless_checked(self, client, visitor, repo):
        set_profile(repo, sections=["points"])
        res = get_public(visitor)
        assert all(set(d) == {"label", "points"} for d in res.json()["discords"])
        assert "avatar" not in res.text and str(OWN) not in res.text and str(OTHER) not in res.text

    def test_setting_takes_effect_on_next_request_without_cache(self, client, visitor):
        assert get_public(visitor).status_code == 404
        put_settings(client, True, ["points"])
        assert get_public(visitor).json()["sections"] == ["points"]
        put_settings(client, True, [])
        assert get_public(visitor).json()["sections"] == []
        put_settings(client, False, [])
        assert get_public(visitor).status_code == 404

    def test_suspended_is_404(self, client, visitor, repo, dashboard_env):
        set_profile(repo, sections=["points"])
        dashboard_env.directory.accounts[OWN] = account(ACCOUNT_ID, (OWN, OTHER), suspended=True)
        assert get_public(visitor).json() == {"error": "not_found"}


class TestMerge:
    def test_merge_survivor_without_profile_stays_off(self, repo):
        old, new = uuid4(), uuid4()
        repo.save_public_profile(old, True, ["points", "voice"])
        repo.merge_user_data(old, new)
        assert repo.get_public_profile(old) is None
        assert repo.get_public_profile(new) is None
