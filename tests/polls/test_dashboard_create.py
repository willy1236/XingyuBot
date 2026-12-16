"""伺服器管理後台 V-03：後台發起投票（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import pytest

from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.polls.create_helpers import (
    OPERATOR,
    client,  # noqa: F401  (fixture)
    poll_count,
    post,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


class TestCreate:
    def test_creates_and_sends(self, client):
        r = post(
            client,
            show_name=True,
            number_of_user_votes=2,
            only_roles=["600"],
            role_weights=[{"role_id": "602", "weight": 3}],
        )
        assert r.status_code == 200, r.text
        data = r.json()
        channel = client.guild.channels[500]
        assert len(channel.sent) == 1
        assert channel.sent[0]["embed"].footer.text == f"投票ID：{data['poll_id']}"
        assert data["message_url"] == f"https://discord.com/channels/{GUILD_ID}/500/9001"

        client.repo.session.expire_all()
        poll = client.repo.get_poll(data["poll_id"])
        assert (poll.creator_id, poll.channel_id, poll.message_id, poll.guild_id) == (OPERATOR, 500, 9001, GUILD_ID)
        assert (poll.show_name, poll.check_results_in_advance, poll.results_only_initiator) == (True, True, False)
        assert (poll.number_of_user_votes, poll.ban_alternate_account_voting, poll.can_change_vote) == (2, False, None)
        assert [o.option_name for o in client.repo.get_poll_options(poll.poll_id)] == ["拉麵", "咖哩"]
        roles = {r.role_id: (r.is_only_role, r.role_magnification) for r in client.repo.get_poll_role(poll.poll_id)}
        assert roles == {600: (True, 1), 602: (False, 3)}

    @pytest.mark.parametrize(
        ("overrides", "path"),
        [
            ({"options": ["甲", "甲"]}, "options.1"),
            ({"channel_id": "999"}, "channel_id"),
        ],
    )
    def test_invalid_input_is_rejected(self, client, overrides, path):
        r = post(client, **overrides)
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_request"
        assert path in [f["path"] for f in r.json()["fields"]]
        assert poll_count(client) == client.before
        assert all(not c.sent for c in client.guild.channels.values())

    def test_bot_cannot_speak(self, client):
        r = post(client, channel_id="502")
        assert r.status_code == 400
        assert r.json() == {
            "error": "bot_missing_permission",
            "fields": [{"path": "channel_id", "reason": "星羽在這個頻道不能發言"}],
        }
        assert poll_count(client) == client.before

    def test_operator_cannot_speak(self, client):
        r = post(client, channel_id="503")
        assert r.status_code == 400
        assert r.json() == {
            "error": "invalid_request",
            "fields": [{"path": "channel_id", "reason": "你在這個頻道不能發言"}],
        }
        assert poll_count(client) == client.before
        assert not client.guild.channels[503].sent

    def test_needs_manage_messages(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        assert post(client).status_code == 403
        assert poll_count(client) == client.before
