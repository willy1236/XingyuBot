"""`task` cog 的 `_add_job` 以 seq 精確比對憑證：同一 `APIType` 的另一組 seq 設定了，也不能讓 job 登記。"""

from unittest.mock import MagicMock

import pytest

from starDiscord.cmds import task as task_module
from starlib.database import APIType


@pytest.fixture
def configured(monkeypatch):
    state: set[tuple[APIType, int]] = set()
    monkeypatch.setattr(task_module.runtime, "is_configured", lambda api_type, seq=1: (api_type, seq) in state)
    return state


def test_add_job_checks_the_exact_seq(configured):
    configured.add((APIType.Google, 1))
    cog = task_module.task(MagicMock())

    cog._add_job((APIType.Google, 4), object(), "cron")

    assert cog.bot.scheduler.add_job.call_count == 0
