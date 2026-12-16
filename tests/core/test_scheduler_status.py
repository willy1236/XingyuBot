"""starDiscord.scheduler_status：週期排程任務最近一次的結果（真的 AsyncIOScheduler，不碰 DB）。"""

import asyncio
from datetime import timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from starDiscord import scheduler_status
from starlib.utils import nowtz


async def ok():
    return None


async def boom():
    raise ValueError("壞掉了")


async def slow():
    await asyncio.sleep(0.6)


def run_scheduler(setup, seconds: float):
    """在新的 loop 上建立 scheduler、install、加 job、跑 seconds 秒後回傳 snapshot。"""

    async def scenario():
        scheduler = AsyncIOScheduler()
        scheduler_status.install(scheduler)
        setup(scheduler)
        scheduler.start()
        await asyncio.sleep(seconds)
        try:
            return scheduler_status.snapshot()
        finally:
            scheduler.shutdown(wait=False)

    return asyncio.run(scenario())


def by_id(jobs):
    return {job.id: job for job in jobs}


def test_results_of_success_error_missed_and_not_yet_run():
    def setup(s):
        now = nowtz()
        s.add_job(ok, "interval", hours=1, id="ok", name="成功", next_run_time=now)
        s.add_job(boom, "interval", hours=1, id="boom", name="失敗", next_run_time=now)
        s.add_job(
            ok,
            "interval",
            hours=1,
            id="late",
            name="錯過",
            next_run_time=now - timedelta(seconds=30),
            misfire_grace_time=1,
        )
        s.add_job(ok, "interval", hours=1, id="idle", name="還沒跑")

    jobs = by_id(run_scheduler(setup, 0.3))

    assert jobs["ok"].last.result == "success"
    assert jobs["ok"].last.duration_ms is not None
    assert jobs["boom"].last.result == "error"
    assert jobs["boom"].last.error.startswith("ValueError: 壞掉了")
    assert "raise ValueError" in jobs["boom"].last.error
    assert jobs["late"].last.result == "missed"
    assert jobs["late"].last.duration_ms is None
    assert jobs["idle"].last is None
    assert jobs["idle"].name == "還沒跑"
    assert jobs["idle"].trigger == "每小時"
    assert jobs["idle"].next_run_at is not None


def test_run_skipped_while_previous_still_running():
    def setup(s):
        s.add_job(slow, IntervalTrigger(seconds=0.2), id="slow", max_instances=1, next_run_time=nowtz())

    jobs = by_id(run_scheduler(setup, 0.5))
    assert jobs["slow"].last.result == "skipped"


def test_problems_come_first_then_by_next_run():
    def setup(s):
        now = nowtz()
        s.add_job(ok, "interval", hours=3, id="later")
        s.add_job(ok, "interval", hours=1, id="sooner")
        s.add_job(boom, "interval", hours=5, id="broken", next_run_time=now)
        s.add_job(ok, "interval", hours=2, id="fine", next_run_time=now)

    assert [job.id for job in run_scheduler(setup, 0.3)] == ["broken", "sooner", "fine", "later"]
