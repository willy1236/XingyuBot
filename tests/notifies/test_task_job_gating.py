"""`task` cog 的 `_add_job`：驗收測試只涵蓋 `on_ready` 的固定 job，這裡補動態加入的 job 與判斷本身。"""

from unittest.mock import MagicMock

import pytest

from starDiscord.cmds import task as task_module
from starlib.database import APIType


@pytest.fixture
def configured(monkeypatch):
    state: set[tuple[APIType, int]] = set()
    monkeypatch.setattr(task_module.runtime, "is_configured", lambda api_type, seq=1: (api_type, seq) in state)
    return state


def test_add_job_registers_only_when_the_credential_is_configured(configured):
    cog = task_module.task(MagicMock())
    func = object()

    cog._add_job((APIType.Google, 1), func, "interval", id="a")
    assert cog.bot.scheduler.add_job.call_count == 0

    configured.add((APIType.Google, 1))
    cog._add_job((APIType.Google, 1), func, "interval", id="a")
    cog.bot.scheduler.add_job.assert_called_once_with(func, "interval", id="a")


def test_add_job_checks_the_exact_seq(configured):
    configured.add((APIType.Google, 1))
    cog = task_module.task(MagicMock())

    cog._add_job((APIType.Google, 4), object(), "cron")

    assert cog.bot.scheduler.add_job.call_count == 0
