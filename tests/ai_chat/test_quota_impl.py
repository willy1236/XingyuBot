"""A-06：驗收測試沒涵蓋的 quota 實作決定——失敗時記憶體不變、閒置成員的視窗會清掉、查詢排序。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from starlib import sqldb as real_sqldb
from starlib.ai_chat import quota
from starlib.utils import nowtz
from tests.ai_chat.fakes import next_guild_id, next_id


@pytest.fixture
def db(repo, monkeypatch, real_quota):
    monkeypatch.setattr(quota, "sqldb", repo)
    for table in ("ai_usage_daily", "ai_key_usage_daily", "ai_runtime_config"):
        repo.session.execute(text(f"DELETE FROM ai_chat.{table}"))
    repo.session.flush()
    quota.load()
    yield repo
    monkeypatch.undo()
    quota.load()
    real_sqldb.release_session()


def _fail_execute(monkeypatch, repo):
    def boom(*args, **kwargs):
        raise SQLAlchemyError("down")

    monkeypatch.setattr(repo.session, "execute", boom)


@pytest.mark.parametrize("value", [0, -1, True, 2**31])
def test_set_config_rejects_bad_values_without_writing(db, value):
    with pytest.raises(ValueError):
        quota.set_config(daily_token_limit=value, per_minute_limit=1, proactive_cooldown_seconds=1, daily_call_limit=1)

    assert quota.get_config() == quota.DEFAULT_CONFIG
    assert db.session.execute(text("SELECT count(*) FROM ai_chat.ai_runtime_config")).scalar() == 0


def test_set_config_db_failure_keeps_old_config(db, monkeypatch):
    _fail_execute(monkeypatch, db)

    with pytest.raises(SQLAlchemyError):
        quota.set_config(daily_token_limit=1, per_minute_limit=1, proactive_cooldown_seconds=1, daily_call_limit=1)

    assert quota.get_config() == quota.DEFAULT_CONFIG


def test_record_db_failure_does_not_count(db, monkeypatch):
    quota.set_config(daily_token_limit=10, per_minute_limit=6, proactive_cooldown_seconds=1, daily_call_limit=1)
    guild_id = next_guild_id()
    _fail_execute(monkeypatch, db)

    with pytest.raises(SQLAlchemyError):
        quota.record(guild_id, next_id(), 10, count_call=True)

    assert quota.check_guild(guild_id) == "ok"
    assert quota.key_usage().calls == 0


def test_idle_members_are_dropped_from_window(db, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(quota.time, "monotonic", lambda: clock[0])
    idle = next_id()
    quota.check(next_guild_id(), idle)
    assert idle in quota._recent

    clock[0] += quota.WINDOW_SECONDS + 1
    quota.check(next_guild_id(), next_id())

    assert idle not in quota._recent


def test_key_usage_reports_pacific_day(db):
    quota.record(next_guild_id(), None, 5, count_call=True)
    quota.record(next_guild_id(), next_id(), 5, count_call=False)

    usage = quota.key_usage()

    assert usage.day == nowtz().astimezone(quota.PACIFIC).date()
    assert usage.calls == 1


def test_usage_queries_sorted_by_tokens(db):
    day = nowtz().date()
    small, big = next_guild_id(), next_guild_id()
    u1, u2 = next_id(), next_id()
    quota.record(small, u1, 10, count_call=True)
    quota.record(big, u1, 30, count_call=True)
    quota.record(big, u2, 50, count_call=True)
    quota.record(big - 10**6, u1, 5, count_call=True)
    db.session.execute(
        text("UPDATE ai_chat.ai_usage_daily SET day = :d WHERE guild_id = :g"),
        {"d": day - timedelta(days=1), "g": big - 10**6},
    )

    assert [u.id for u in quota.usage_by_guild(day)] == [big, small]
    assert [(u.id, u.tokens) for u in quota.usage_by_member(day, big)] == [(u2, 50), (u1, 30)]


def test_late_record_from_yesterday_keeps_todays_counts(db, monkeypatch):
    """跨日時較早開始、較晚寫完的 `record` 不能把記憶體換回前一天。"""
    quota.set_config(daily_token_limit=1000, per_minute_limit=6, proactive_cooldown_seconds=1, daily_call_limit=100)
    guild_id = next_guild_id()
    yesterday = nowtz()
    today = yesterday + timedelta(days=1)
    monkeypatch.setattr(quota, "nowtz", lambda: today)
    quota.record(guild_id, next_id(), 1000, count_call=True)

    times = iter([yesterday])
    monkeypatch.setattr(quota, "nowtz", lambda: next(times, today))
    quota.record(guild_id, next_id(), 5, count_call=True)

    monkeypatch.setattr(quota, "nowtz", lambda: today)
    assert quota.check_guild(guild_id) == "limited"
    assert quota.key_usage().calls == 1


def test_invalid_runtime_config_row_falls_back_to_defaults(db, caplog):
    db.session.execute(
        text(
            "INSERT INTO ai_chat.ai_runtime_config (id, daily_token_limit, per_minute_limit, "
            "proactive_cooldown_seconds, daily_call_limit, updated_at) VALUES (1, 0, 6, 600, 490, now())"
        )
    )

    quota.load()

    assert quota.get_config() == quota.DEFAULT_CONFIG
    assert "ai_runtime_config" in caplog.text
