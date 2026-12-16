"""投票核心 V-00：結算（鎖、重讀、訊息更新）、建立並發送、刪除（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest
from sqlmodel import select

from starDiscord.uiElement import view as view_module
from starDiscord.uiElement.view import PollSendError, PollView
from starlib.database import Poll, PollOption, PollRole
from tests.polls.core_helpers import (
    CHANNEL_ID,
    CREATOR,
    GUILD_ID,
    FakeBot,
    FakeChannel,
    FakeMessage,
    add_poll,
    fake_chart,  # noqa: F401  (fixture)
    http_error,
    stored,
)

REAL_GENERATE_CHART = PollView.generate_chart


def run_finish(repo, poll: Poll, bot: FakeBot, edit=None, times: int = 1):
    async def go():
        views = [PollView(poll, repo, bot) for _ in range(times)]  # type: ignore[arg-type]
        return await asyncio.gather(*(v.finish(edit=edit) for v in views))

    return asyncio.run(go())


class TestFinish:
    def test_edits_message_and_ends(self, repo):
        message = FakeMessage()
        poll = add_poll(repo)
        (outcome,) = run_finish(repo, poll, FakeBot(FakeChannel(message)))
        assert (outcome.status, outcome.message_failure) == ("ok", None)
        row = stored(repo, poll.poll_id)
        assert row.end_at is not None
        assert row.message_failure is None
        [edit] = message.edits
        assert "甲： 2票" in edit["embed"].description
        assert [f.filename for f in edit["files"]] == ["pie.png"]
        assert len(edit["view"].children) == 0

    def test_no_votes_ends_without_chart(self, repo, monkeypatch):
        """沒有人投票：matplotlib 對全 0 的資料會丟 ValueError，結算要照常完成、不附圖"""
        monkeypatch.setattr(PollView, "generate_chart", REAL_GENERATE_CHART)
        message = FakeMessage()
        poll = add_poll(repo, votes=False)
        (outcome,) = run_finish(repo, poll, FakeBot(FakeChannel(message)))
        assert (outcome.status, outcome.message_failure) == ("ok", None)
        [edit] = message.edits
        assert edit["files"] == []
        assert "甲： 0票" in edit["embed"].description

    def test_message_deleted(self, repo):
        poll = add_poll(repo)
        (outcome,) = run_finish(repo, poll, FakeBot(FakeChannel(None)))
        assert outcome.message_failure == "message_missing"
        assert stored(repo, poll.poll_id).end_at is not None

    @pytest.mark.parametrize(
        ("error", "code"),
        [(http_error(discord.Forbidden, 403), "no_permission")],
    )
    def test_edit_errors(self, repo, error, code):
        poll = add_poll(repo)
        (outcome,) = run_finish(repo, poll, FakeBot(FakeChannel(FakeMessage(error))))
        assert outcome.message_failure == code
        assert stored(repo, poll.poll_id).message_failure == code

    def test_concurrent_finish_ends_once(self, repo):
        message = FakeMessage()
        poll = add_poll(repo)
        outcomes = run_finish(repo, poll, FakeBot(FakeChannel(message)), times=2)
        assert sorted(o.status for o in outcomes) == ["already_ended", "ok"]
        assert len(message.edits) == 1


class TestDeletedDuringFinish:
    """更新訊息期間投票被後台刪掉：第二次寫入 0 rows matched，視為 not_found，不丟 StaleDataError"""

    def test_stale_second_write_is_not_found(self, repo, monkeypatch):
        from sqlalchemy.orm.exc import StaleDataError

        poll = add_poll(repo)
        real_merge = repo.merge

        def merge(obj):
            if repo.get_poll(obj.poll_id) is None:
                raise StaleDataError("UPDATE matched 0 rows")
            return real_merge(obj)

        async def edit(**kwargs):
            repo.delete_poll(poll.poll_id)
            raise http_error(discord.NotFound, 404)

        monkeypatch.setattr(repo, "merge", merge)
        (outcome,) = run_finish(repo, poll, FakeBot(None), edit=edit)
        assert outcome.status == "not_found"
        assert stored(repo, poll.poll_id) is None


class TestDeletePoll:
    def test_removes_all_related_rows_only_for_that_poll(self, repo):
        poll = add_poll(repo)
        other = add_poll(repo)
        repo.merge(PollRole(poll_id=poll.poll_id, role_id=1, is_only_role=True, role_magnification=1))
        repo.merge(PollRole(poll_id=other.poll_id, role_id=1, is_only_role=True, role_magnification=1))
        repo.delete_poll(poll.poll_id)
        repo.session.expire_all()
        assert repo.get_poll(poll.poll_id) is None
        assert repo.get_poll_options(poll.poll_id) == []
        assert repo.get_poll_role(poll.poll_id) == []
        assert repo.get_users_poll(poll.poll_id) == []
        assert repo.get_poll(other.poll_id) is not None
        assert len(repo.get_poll_options(other.poll_id)) == 2
        assert len(repo.get_poll_role(other.poll_id)) == 1
        assert len(repo.get_users_poll(other.poll_id)) == 2


def create_kwargs(**overrides):
    kwargs = {
        "bot": FakeBot(FakeChannel(FakeMessage())),
        "creator_id": CREATOR,
        "guild_id": GUILD_ID,
        "title": "標題",
        "options": ["甲", "乙", "丙"],
        "show_name": False,
        "check_results_in_advance": True,
        "results_only_initiator": False,
        "number_of_user_votes": 2,
        "ban_alternate_account_voting": False,
        "only_roles": [10],
        "role_weights": {10: 3, 11: 5},
    }
    kwargs.update(overrides)
    return kwargs


class TestCreateAndSend:
    def make(self, repo, monkeypatch, send, **overrides):
        monkeypatch.setattr(view_module, "sqldb", repo)

        async def go():
            guild = SimpleNamespace(get_member=lambda uid: None, get_role=lambda rid: None)
            kwargs = create_kwargs(**overrides)
            kwargs["bot"].get_guild = lambda gid: guild
            return await PollView.create_and_send(send, CHANNEL_ID, **kwargs)

        return asyncio.run(go())

    def test_stores_message_channel_options_and_roles(self, repo, monkeypatch):
        sent = []

        async def send(embed, view):
            sent.append((embed, view))
            return SimpleNamespace(id=777)

        poll = self.make(repo, monkeypatch, send)
        repo.session.expire_all()
        row = repo.get_poll(poll.poll_id)
        assert (row.message_id, row.channel_id) == (777, CHANNEL_ID)
        assert (row.title, row.creator_id, row.number_of_user_votes, row.can_change_vote) == ("標題", CREATOR, 2, None)
        assert [o.option_name for o in repo.get_poll_options(poll.poll_id)] == ["甲", "乙", "丙"]
        roles = {r.role_id: (r.is_only_role, r.role_magnification) for r in repo.get_poll_role(poll.poll_id)}
        assert roles == {10: (True, 3), 11: (False, 5)}
        assert len(sent) == 1

    @pytest.mark.parametrize(
        ("error", "code"),
        [(http_error(discord.Forbidden, 403), "no_permission")],
    )
    def test_send_failure_removes_poll(self, repo, monkeypatch, error, code):
        before = len(repo.session.exec(select(Poll)).all())

        async def send(embed, view):
            raise error

        with pytest.raises(PollSendError) as exc:
            self.make(repo, monkeypatch, send)
        assert exc.value.code == code
        repo.session.expire_all()
        assert len(repo.session.exec(select(Poll)).all()) == before
        assert repo.session.exec(select(PollOption).where(PollOption.option_name == "丙")).all() == []


class TestCreateAndSendOrphan:
    @pytest.mark.parametrize("delete_error", [None])
    def test_db_failure_after_send_deletes_message_and_poll(self, repo, monkeypatch, delete_error):
        monkeypatch.setattr(view_module, "sqldb", repo)
        message = SimpleNamespace(id=777, deleted=False)

        async def delete():
            if delete_error:
                raise delete_error
            message.deleted = True

        message.delete = delete

        async def send(embed, view):
            return message

        real_merge = repo.merge

        def merge(obj):
            if isinstance(obj, Poll):
                raise RuntimeError("db down")
            return real_merge(obj)

        monkeypatch.setattr(repo, "merge", merge)
        before = len(repo.session.exec(select(Poll)).all())

        async def go():
            kwargs = create_kwargs()
            kwargs["bot"].get_guild = lambda gid: SimpleNamespace(
                get_member=lambda uid: None, get_role=lambda rid: None
            )
            await PollView.create_and_send(send, CHANNEL_ID, **kwargs)

        with pytest.raises(RuntimeError, match="db down"):
            asyncio.run(go())
        assert message.deleted is (delete_error is None)
        repo.session.expire_all()
        assert len(repo.session.exec(select(Poll)).all()) == before
