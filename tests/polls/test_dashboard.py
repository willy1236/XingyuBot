"""伺服器管理後台 V-01：投票清單與詳細頁（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import pytest

from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.polls.dashboard_helpers import (
    CREATOR,
    LEFT,
    MEMBER,
    OTHER_GUILD,
    URL,
    add_poll,
    client,  # noqa: F401  (fixture)
    vote,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


class TestList:
    def test_other_guild_not_listed(self, client):
        add_poll(client, guild_id=OTHER_GUILD)
        assert client.get(URL).json()["polls"] == []


class TestAccess:
    def test_needs_manage_messages(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        poll = add_poll(client)
        assert client.get(URL).status_code == 403
        assert client.get(f"{URL}/{poll.poll_id}").status_code == 403

    def test_other_guild_poll_is_404(self, client):
        poll = add_poll(client, guild_id=OTHER_GUILD)
        r = client.get(f"{URL}/{poll.poll_id}")
        assert r.status_code == 404
        assert r.json()["error"] == "poll_not_found"


class TestDetail:
    def test_everyone_sees_weighted_counts_and_names(self, client):
        poll = add_poll(client)
        vote(client, poll, MEMBER, 1, weight=3, minutes=1)
        vote(client, poll, LEFT, 1, minutes=2)
        vote(client, poll, CREATOR, 2, minutes=3)
        body = client.get(f"{URL}/{poll.poll_id}").json()
        assert body["results_visibility"] == "everyone"
        assert body["options"] == [{"option_id": 1, "name": "甲"}, {"option_id": 2, "name": "乙"}]
        assert body["counts"] == [
            {"option_id": 1, "name": "甲", "count": 4},
            {"option_id": 2, "name": "乙", "count": 1},
        ]
        assert body["voter_count"] == 3
        assert [(v["user_id"], v["name"], v["left"], v["option_id"], v["weight"]) for v in body["votes"]] == [
            (str(MEMBER), "成員", False, 1, 3),
            (str(LEFT), None, True, 1, 1),
            (str(CREATOR), "發起人", False, 2, 1),
        ]
        assert body["votes"][0]["voted_at"].endswith("+00:00") or "+" in body["votes"][0]["voted_at"]

    def test_anonymous_has_no_votes(self, client):
        poll = add_poll(client, show_name=False)
        vote(client, poll, MEMBER, 1)
        body = client.get(f"{URL}/{poll.poll_id}").json()
        assert body["counts"][0]["count"] == 1
        assert body["votes"] is None
        assert body["show_name"] is False

    def test_creator_only_hides_from_other_admin(self, client):
        poll = add_poll(client, only_initiator=True)
        vote(client, poll, MEMBER, 1)
        body = client.get(f"{URL}/{poll.poll_id}").json()
        assert body["results_visibility"] == "creator_only"
        assert body["viewer"] == {"role": "member", "can_manage": False}
        assert body["counts"] is None
        assert body["votes"] is None

    def test_ban_alt_excluded_from_counts_and_votes(self, client):
        from starlib.database import UserAccount

        poll = add_poll(client, ban_alt=True)
        vote(client, poll, MEMBER, 1)
        vote(client, poll, LEFT, 1)
        client.repo.add(UserAccount(main_account=MEMBER, alternate_account=LEFT))
        body = client.get(f"{URL}/{poll.poll_id}").json()
        assert body["counts"][0]["count"] == 1
        assert [v["user_id"] for v in body["votes"]] == [str(MEMBER)]
