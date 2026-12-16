"""投票截止時間 V-04：排程、自動結算、訊息顯示（假 Discord 與假 scheduler，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from apscheduler.jobstores.base import JobLookupError

from starDiscord.cmds import bot_event
from starDiscord.uiElement.view import PollView
from starlib import sclient
from starlib.utils import nowtz
from tests.polls.core_helpers import (
    FakeBot,
    FakeChannel,
    FakeMessage,
    add_poll,
    fake_chart,  # noqa: F401  (fixture)
    stored,
)
from tests.polls.create_helpers import (
    client,  # noqa: F401  (fixture)
    post,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


class FakeScheduler:
    def __init__(self):
        self.jobs: dict[str, dict] = {}

    def add_job(self, func, trigger, id, replace_existing=False, **kwargs):
        self.jobs[id] = {"func": func, "run_at": trigger.run_date, **kwargs}

    def remove_job(self, job_id):
        if job_id not in self.jobs:
            raise JobLookupError(job_id)
        del self.jobs[job_id]


class SchedBot(FakeBot):
    def __init__(self, channel: FakeChannel | None):
        super().__init__(channel)
        self.scheduler = FakeScheduler()


def build(poll, repo, bot) -> PollView:
    """discord.ui.View 建立時需要執行中的 event loop"""

    async def make():
        return PollView(poll, repo, bot)  # type: ignore[arg-type]

    return asyncio.run(make())


def with_deadline(repo, poll, delta: timedelta):
    poll.deadline = (nowtz() + delta).replace(microsecond=0)
    return repo.merge(poll)


class TestSchedule:
    def test_future_deadline_scheduled_at_deadline(self, repo):
        poll = with_deadline(repo, add_poll(repo), timedelta(hours=1))
        bot = SchedBot(None)
        build(poll, repo, bot).schedule_end()  # type: ignore[arg-type]
        assert bot.scheduler.jobs[f"poll_end_{poll.poll_id}"]["run_at"] == poll.deadline

    def test_job_never_misfires(self, repo):
        """event loop 被阻塞超過 1 秒時 job 不能被 APScheduler 跳過"""
        poll = with_deadline(repo, add_poll(repo), timedelta(hours=1))
        bot = SchedBot(None)
        build(poll, repo, bot).schedule_end()
        assert bot.scheduler.jobs[f"poll_end_{poll.poll_id}"]["misfire_grace_time"] is None


class TestAutoEnd:
    def test_auto_end_finishes_and_updates_message(self, repo):
        message = FakeMessage()
        poll = with_deadline(repo, add_poll(repo), timedelta(minutes=2))
        bot = SchedBot(FakeChannel(message))
        view = build(poll, repo, bot)
        view.schedule_end()
        asyncio.run(bot.scheduler.jobs[f"poll_end_{poll.poll_id}"]["func"]())
        row = stored(repo, poll.poll_id)
        assert row.end_at is not None
        assert row.message_failure is None
        assert len(message.edits) == 1
        assert bot.scheduler.jobs == {}

    def test_manual_finish_removes_job_and_auto_end_does_nothing(self, repo):
        message = FakeMessage()
        poll = with_deadline(repo, add_poll(repo), timedelta(minutes=2))
        bot = SchedBot(FakeChannel(message))
        view = build(poll, repo, bot)
        view.schedule_end()
        job_func = bot.scheduler.jobs[f"poll_end_{poll.poll_id}"]["func"]

        async def go():
            assert (await view.finish()).status == "ok"
            assert bot.scheduler.jobs == {}
            await job_func()  # 假設 job 已在執行中才被移除

        asyncio.run(go())
        assert len(message.edits) == 1


class LoadBot(SchedBot):
    def __init__(self, channel: FakeChannel | None):
        super().__init__(channel)
        self.views: list[PollView] = []

    def add_view(self, view, message_id=None):
        self.views.append(view)


def run_load(repo, bot):
    async def go():
        bot_event.load_poll_views(bot, repo, nowtz())
        await asyncio.sleep(0.2)  # 讓 create_task 的結算跑完

    asyncio.run(go())


class TestStartupLoad:
    def test_catch_up_job_ends_poll(self, repo):
        message = FakeMessage()
        poll = with_deadline(repo, add_poll(repo), timedelta(hours=-3))
        bot = LoadBot(FakeChannel(message))
        run_load(repo, bot)
        asyncio.run(bot.scheduler.jobs[f"poll_end_{poll.poll_id}"]["func"]())
        assert stored(repo, poll.poll_id).end_at is not None
        assert len(message.edits) == 1

    def test_poll_with_deadline_skips_30_day_rule(self, repo):
        poll = with_deadline(repo, add_poll(repo, created_days_ago=31), timedelta(hours=3))
        bot = LoadBot(FakeChannel(FakeMessage()))
        run_load(repo, bot)
        assert stored(repo, poll.poll_id).end_at is None
        assert len(bot.views) == 1


class TestDashboardCreate:
    """後台發起帶 deadline：驗證、存入、排程"""

    @pytest.fixture
    def api(self, client):
        client.scheduler = FakeScheduler()
        sclient.bot.scheduler = client.scheduler  # type: ignore[union-attr]
        return client

    def future(self, **delta) -> datetime:
        return nowtz() + timedelta(**delta)

    def test_deadline_is_saved_and_scheduled(self, api):
        deadline = self.future(hours=2).replace(microsecond=0)
        r = post(api, deadline=deadline.isoformat())
        assert r.status_code == 200, r.text
        poll_id = r.json()["poll_id"]
        api.repo.session.expire_all()
        assert api.repo.get_poll(poll_id).deadline == deadline
        assert api.scheduler.jobs[f"poll_end_{poll_id}"]["run_at"] == deadline
        embed = api.guild.channels[500].sent[0]["embed"]
        assert f"<t:{int(deadline.timestamp())}:f>" in embed.description
