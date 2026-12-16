"""伺服器管理後台 V-02：結算與刪除投票（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import discord
import pytest
from apscheduler.jobstores.base import JobLookupError

from starlib import sclient
from starlib.database import PollRole, UserPoll
from starServer.dashboard import polls_actions
from tests.helpers.dashboard_auth import FRONTEND
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.polls.core_helpers import (
    fake_chart,  # noqa: F401  (fixture)
    http_error,
)
from tests.polls.dashboard_helpers import (
    MEMBER,
    OTHER_GUILD,
    VIEWER,
    add_poll,
    client,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.usefixtures("dashboard_env")

URL = f"/dashboard/guilds/{GUILD_ID}/polls"
HEADERS = {"Origin": FRONTEND}


class FakeMessage:
    def __init__(self, error: Exception | None = None):
        self.edits: list[dict] = []
        self.deleted = 0
        self.error = error

    async def edit(self, **kwargs):
        if self.error:
            raise self.error
        self.edits.append(kwargs)

    async def delete(self):
        if self.error:
            raise self.error
        self.deleted += 1


class FakeChannel:
    name = "投票頻道"

    def __init__(self, message: FakeMessage):
        self.message = message

    def permissions_for(self, member):
        return discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)

    async def fetch_message(self, mid: int):
        if self.message.error:
            raise self.message.error
        return self.message

    def get_partial_message(self, mid: int):
        return self.message


class FakeScheduler:
    """V-04 才有 poll_end_ job；這裡的 job 一律不存在"""

    def __init__(self):
        self.removed: list[str] = []

    def remove_job(self, job_id: str):
        self.removed.append(job_id)
        raise JobLookupError(job_id)


@pytest.fixture
def acl(client, monkeypatch):
    monkeypatch.setattr(polls_actions, "sqldb", client.repo)
    client.message = FakeMessage()
    client.guild.channels[500] = FakeChannel(client.message)
    client.bot.scheduler = FakeScheduler()

    async def fetch_channel(cid: int):
        raise http_error(discord.NotFound, 404)

    client.bot.fetch_channel = fetch_channel
    assert sclient.bot is client.bot
    return client


def end(c, poll_id: int):
    return c.post(f"{URL}/{poll_id}/end", headers=HEADERS)


def delete(c, poll_id: int):
    return c.delete(f"{URL}/{poll_id}", headers=HEADERS)


def as_creator(c, poll):
    """把投票的發起人換成操作者"""
    poll.creator_id = VIEWER
    c.repo.merge(poll)


def stored(c, poll_id: int):
    c.repo.session.expire_all()
    return c.repo.get_poll(poll_id)


class TestEnd:
    def test_creator_ends_and_message_is_updated(self, acl):
        poll = add_poll(acl)
        as_creator(acl, poll)
        r = end(acl, poll.poll_id)
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "message_failure": None, "message_failure_text": None}
        assert stored(acl, poll.poll_id).end_at is not None
        assert len(acl.message.edits) == 1

    def test_non_creator_manager_gets_403(self, acl):
        poll = add_poll(acl)  # 發起人在伺服器裡
        r = end(acl, poll.poll_id)
        assert r.status_code == 403
        assert r.json() == {"error": "not_poll_manager"}
        assert stored(acl, poll.poll_id).end_at is None

    def test_unknown_or_other_guild_poll_is_404(self, acl):
        other = add_poll(acl, guild_id=OTHER_GUILD)
        assert end(acl, other.poll_id).status_code == 404
        assert end(acl, 999999).json() == {"error": "poll_not_found"}

    def test_requires_manage_messages(self, acl):
        acl.discord_env.guilds = []
        poll = add_poll(acl)
        assert end(acl, poll.poll_id).status_code == 403


class TestDelete:
    def test_creator_deletes_message_and_all_data(self, acl):
        poll = add_poll(acl)
        as_creator(acl, poll)
        acl.repo.add_user_poll(poll.poll_id, MEMBER, 1, poll.created_at, 1)
        acl.repo.merge(PollRole(poll_id=poll.poll_id, role_id=600, is_only_role=True, role_magnification=1))
        r = delete(acl, poll.poll_id)
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "message_failure": None, "message_failure_text": None}
        assert acl.message.deleted == 1
        acl.repo.session.expire_all()
        assert acl.repo.get_poll(poll.poll_id) is None
        assert acl.repo.get_poll_options(poll.poll_id) == []
        assert acl.repo.get_poll_role(poll.poll_id) == []
        assert not acl.repo.session.query(UserPoll).filter(UserPoll.poll_id == poll.poll_id).all()
        assert f"poll_end_{poll.poll_id}" in acl.bot.scheduler.removed

    def test_non_creator_manager_gets_403_and_nothing_is_deleted(self, acl):
        poll = add_poll(acl)
        r = delete(acl, poll.poll_id)
        assert r.status_code == 403
        assert r.json() == {"error": "not_poll_manager"}
        assert acl.message.deleted == 0
        assert stored(acl, poll.poll_id) is not None

    def test_unknown_and_other_guild_poll_is_already_deleted(self, acl):
        other = add_poll(acl, guild_id=OTHER_GUILD)
        assert delete(acl, other.poll_id).json()["status"] == "already_deleted"
        assert stored(acl, other.poll_id) is not None
        assert delete(acl, 999999).json()["status"] == "already_deleted"
