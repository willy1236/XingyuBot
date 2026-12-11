"""A-06：用量上限與 rate limit——`starlib.ai_chat.quota` 與管線的 ⏳。

儲存層把 `quota` 的 `sqldb` 換成 `repo`（外層交易，測完 rollback），並在交易內清空 `ai_usage_daily`、
`ai_key_usage_daily`、`ai_runtime_config`，讓全域呼叫數不受其他測試寫入的資料影響；結束時用真的測試資料庫重新 `load()`。
「被擋時 limited 加一」在 thread 寫 DB，與管線測試一樣走真的測試資料庫，結束時刪掉寫入的列。

日期與時間以 `quota` 模組裡的 `nowtz` 為準：用量依台灣日期（`nowtz().date()`），整把 key 的每日呼叫上限依
`nowtz()` 換算的太平洋日期（`America/Los_Angeles`，與 Google RPD 同步換日，記在 `ai_key_usage_daily`）；
60 秒視窗的測試另外凍結 `time.monotonic`／`time.time`，實作用其中任一種時鐘都可以。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message, next_guild_id, next_id

PACIFIC = ZoneInfo("America/Los_Angeles")
TAIWAN = nowtz().tzinfo

DEFAULTS = {
    "daily_token_limit": 200000,
    "per_minute_limit": 6,
    "proactive_cooldown_seconds": 600,
    "daily_call_limit": 490,
}


def config(**overrides) -> dict:
    return {**DEFAULTS, **overrides}


def cfg_value(cfg, name: str):
    return cfg[name] if isinstance(cfg, dict) else getattr(cfg, name)


class Clock:
    """凍結 `quota.nowtz`；`freeze_monotonic()` 另外凍結 `time.monotonic`／`time.time`。"""

    def __init__(self, monkeypatch, now: datetime):
        from starlib.ai_chat import quota

        self.now = now
        self._mono = 1_000_000.0
        self._mp = monkeypatch
        monkeypatch.setattr(quota, "nowtz", lambda: self.now, raising=False)

    def freeze_monotonic(self) -> None:
        self._mp.setattr(time, "monotonic", lambda: self._mono)
        self._mp.setattr(time, "time", lambda: self._mono)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self._mono += seconds


def check(guild_id: int, user_id: int) -> str:
    """在 event loop 裡呼叫，同管線的呼叫情境（被擋時的 DB 寫入可能用 loop 放到 thread）。"""
    from starlib.ai_chat import quota

    async def run():
        return quota.check(guild_id, user_id)

    return asyncio.run(run())


def check_guild(guild_id: int) -> str:
    from starlib.ai_chat import quota

    async def run():
        return quota.check_guild(guild_id)

    return asyncio.run(run())


@pytest.fixture
def quota_db(repo, monkeypatch, real_quota):
    from starlib.ai_chat import quota

    monkeypatch.setattr(quota, "sqldb", repo, raising=False)
    repo.session.execute(text("DELETE FROM ai_chat.ai_usage_daily"))
    repo.session.execute(text("DELETE FROM ai_chat.ai_key_usage_daily"))
    repo.session.execute(text("DELETE FROM ai_chat.ai_runtime_config"))
    repo.session.flush()
    quota.load()
    yield repo
    monkeypatch.undo()
    quota.load()
    real_sqldb.release_session()


@pytest.fixture
def quota_rows(real_quota):
    """走真的測試資料庫；把用到的伺服器 ID 加進回傳的串列，結束時刪掉它們的用量與上限設定，再重新載入。"""
    from starlib.ai_chat import quota

    guilds: list[int] = []
    yield guilds
    with real_sqldb.engine.begin() as conn:
        conn.execute(text("DELETE FROM ai_chat.ai_runtime_config"))
        if guilds:
            conn.execute(text("DELETE FROM ai_chat.ai_usage_daily WHERE guild_id = ANY(:ids)"), {"ids": guilds})
    quota.load()
    real_sqldb.release_session()


def usage_row(session_or_conn, day, guild_id: int, user_id: int):
    return (
        session_or_conn.execute(
            text(
                "SELECT calls, tokens, limited FROM ai_chat.ai_usage_daily "
                "WHERE day = :day AND guild_id = :g AND user_id = :u"
            ),
            {"day": day, "g": guild_id, "u": user_id},
        )
        .mappings()
        .first()
    )


# ── 設定 ──────────────────────────────────────────────────


class TestConfig:
    def test_defaults_without_row(self, quota_db):
        from starlib.ai_chat import quota

        cfg = quota.get_config()

        for name, value in DEFAULTS.items():
            assert cfg_value(cfg, name) == value, name

    def test_set_config_persists_and_reloads(self, quota_db):
        from starlib.ai_chat import quota

        wanted = {
            "daily_token_limit": 1000,
            "per_minute_limit": 3,
            "proactive_cooldown_seconds": 120,
            "daily_call_limit": 100,
        }

        quota.set_config(**wanted)

        for name, value in wanted.items():
            assert cfg_value(quota.get_config(), name) == value, name
        row = quota_db.session.execute(text("SELECT * FROM ai_chat.ai_runtime_config")).mappings().all()
        assert len(row) == 1 and row[0]["id"] == 1
        assert {k: row[0][k] for k in wanted} == wanted
        quota.load()
        for name, value in wanted.items():
            assert cfg_value(quota.get_config(), name) == value, name


# ── 每人每分鐘 ────────────────────────────────────────────


class TestPerMinute:
    def test_limit_is_shared_across_guilds(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(per_minute_limit=2))
        user_id = next_id()

        assert check(next_guild_id(), user_id) == "ok"
        assert check(next_guild_id(), user_id) == "ok"
        assert check(next_guild_id(), user_id) == "limited"
        assert check(next_guild_id(), next_id()) == "ok"

    def test_default_limit_is_6(self, quota_db):
        guild_id, user_id = next_guild_id(), next_id()

        assert [check(guild_id, user_id) for _ in range(7)] == ["ok"] * 6 + ["limited"]

    def test_lowered_limit_takes_effect_immediately(self, quota_db):
        from starlib.ai_chat import quota

        guild_id, user_id = next_guild_id(), next_id()
        assert check(guild_id, user_id) == "ok"
        assert check(guild_id, user_id) == "ok"

        quota.set_config(**config(per_minute_limit=2))

        assert check(guild_id, user_id) == "limited"

    def test_window_is_60_seconds_and_limited_attempts_do_not_count(self, quota_db, monkeypatch):
        from starlib.ai_chat import quota

        quota.set_config(**config(per_minute_limit=1))
        clock = Clock(monkeypatch, nowtz())
        clock.freeze_monotonic()
        guild_id, user_id = next_guild_id(), next_id()

        assert check(guild_id, user_id) == "ok"
        clock.advance(30)
        assert check(guild_id, user_id) == "limited"
        clock.advance(31)
        assert check(guild_id, user_id) == "ok"


# ── 每伺服器每日 token ────────────────────────────────────


class TestGuildTokens:
    def test_guild_at_token_limit_is_limited_for_everyone_there(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_token_limit=1000))
        guild_id, other_guild = next_guild_id(), next_guild_id()

        quota.record(guild_id, next_id(), 999, count_call=True)
        assert check(guild_id, next_id()) == "ok"
        assert check_guild(guild_id) == "ok"

        quota.record(guild_id, next_id(), 1, count_call=True)
        assert check(guild_id, next_id()) == "limited"
        assert check_guild(guild_id) == "limited"
        assert check(other_guild, next_id()) == "ok"
        assert check_guild(other_guild) == "ok"

    def test_extraction_tokens_count_toward_guild_limit(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_token_limit=1000))
        guild_id = next_guild_id()

        quota.record(guild_id, next_id(), 1000, count_call=False)

        assert check(guild_id, next_id()) == "limited"

    def test_raised_token_limit_takes_effect_immediately(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_token_limit=1000))
        guild_id = next_guild_id()
        quota.record(guild_id, next_id(), 1000, count_call=True)
        assert check(guild_id, next_id()) == "limited"

        quota.set_config(**config(daily_token_limit=2000))

        assert check(guild_id, next_id()) == "ok"

    def test_recovers_after_taiwan_midnight(self, quota_db, monkeypatch):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_token_limit=1000))
        clock = Clock(monkeypatch, nowtz().replace(hour=23, minute=59, second=0, microsecond=0))
        guild_id = next_guild_id()
        quota.record(guild_id, next_id(), 1000, count_call=True)
        assert check(guild_id, next_id()) == "limited"

        clock.advance(120)

        assert check(guild_id, next_id()) == "ok"
        assert check_guild(guild_id) == "ok"


# ── 整把 key 的每日呼叫次數 ───────────────────────────────


class TestDailyCalls:
    def test_global_calls_limit_every_guild(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=3))
        quota.record(next_guild_id(), next_id(), 10, count_call=True)
        quota.record(next_guild_id(), next_id(), 10, count_call=True)
        assert check(next_guild_id(), next_id()) == "ok"
        assert check_guild(next_guild_id()) == "ok"

        quota.record(next_guild_id(), None, 10, count_call=True)  # 主動插話也算

        assert check(next_guild_id(), next_id()) == "limited"
        assert check(next_guild_id(), next_id()) == "limited"
        assert check_guild(next_guild_id()) == "limited"

    def test_non_call_records_do_not_count(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=1))
        for _ in range(3):
            quota.record(next_guild_id(), next_id(), 10, count_call=False)

        assert check(next_guild_id(), next_id()) == "ok"

    def test_raised_call_limit_takes_effect_immediately(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=1))
        quota.record(next_guild_id(), next_id(), 10, count_call=True)
        assert check(next_guild_id(), next_id()) == "limited"

        quota.set_config(**config(daily_call_limit=2))

        assert check(next_guild_id(), next_id()) == "ok"

    # 夏令（PDT）、標準時間（PST），以及切換日當天（3/8 少一小時、11/1 多一小時）
    @pytest.mark.parametrize("day", ["2026-07-15", "2026-12-15", "2026-03-08", "2026-11-01"])
    def test_recovers_after_pacific_midnight(self, quota_db, monkeypatch, day):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=1))
        pacific_2359 = datetime.fromisoformat(day).replace(hour=23, minute=59, tzinfo=PACIFIC)
        clock = Clock(monkeypatch, pacific_2359.astimezone(TAIWAN))
        quota.record(next_guild_id(), next_id(), 10, count_call=True)
        assert check(next_guild_id(), next_id()) == "limited"

        clock.advance(120)

        assert check(next_guild_id(), next_id()) == "ok"
        assert check_guild(next_guild_id()) == "ok"

    def test_taiwan_midnight_does_not_reset_call_limit(self, quota_db, monkeypatch):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=1))
        clock = Clock(monkeypatch, datetime(2026, 7, 15, 23, 59, tzinfo=TAIWAN))
        quota.record(next_guild_id(), next_id(), 10, count_call=True)
        assert check(next_guild_id(), next_id()) == "limited"

        clock.advance(120)  # 台灣已是 7/16，太平洋仍是 7/15

        assert check(next_guild_id(), next_id()) == "limited"
        assert check_guild(next_guild_id()) == "limited"


# ── record 與 load ────────────────────────────────────────


class TestRecordAndLoad:
    def test_record_accumulates_calls_and_tokens(self, quota_db):
        from starlib.ai_chat import quota

        guild_id, user_id = next_guild_id(), next_id()

        quota.record(guild_id, user_id, 100, count_call=True)
        quota.record(guild_id, user_id, 100, count_call=True)
        quota.record(guild_id, user_id, 50, count_call=False)

        row = usage_row(quota_db.session, nowtz().date(), guild_id, user_id)
        assert (row["calls"], row["tokens"], row["limited"]) == (2, 250, 0)

    def test_record_without_user_goes_to_user_0(self, quota_db):
        from starlib.ai_chat import quota

        guild_id = next_guild_id()

        quota.record(guild_id, None, 30, count_call=True)

        row = usage_row(quota_db.session, nowtz().date(), guild_id, 0)
        assert (row["calls"], row["tokens"]) == (1, 30)

    def test_record_uses_quota_day(self, quota_db, monkeypatch):
        from starlib.ai_chat import quota

        day = nowtz().replace(hour=12) - timedelta(days=3)
        Clock(monkeypatch, day)
        guild_id, user_id = next_guild_id(), next_id()

        quota.record(guild_id, user_id, 10, count_call=True)

        assert usage_row(quota_db.session, day.date(), guild_id, user_id) is not None

    def test_load_reads_config_and_today_usage(self, quota_db):
        from starlib.ai_chat import quota

        today = nowtz().date()
        guild_id = next_guild_id()
        quota_db.session.execute(
            text(
                "INSERT INTO ai_chat.ai_runtime_config "
                "(id, daily_token_limit, per_minute_limit, proactive_cooldown_seconds, daily_call_limit, updated_at) "
                "VALUES (1, 500, 4, 300, 50, :at)"
            ),
            {"at": nowtz()},
        )
        quota_db.session.execute(
            text(
                "INSERT INTO ai_chat.ai_usage_daily (day, guild_id, user_id, calls, tokens, limited) "
                "VALUES (:day, :g, :u1, 2, 300, 0), (:day, :g, :u2, 1, 200, 0), "
                "(:yesterday, :other, :u1, 1, 999999, 0)"
            ),
            {
                "day": today,
                "yesterday": today - timedelta(days=1),
                "g": guild_id,
                "other": next_guild_id(),
                "u1": next_id(),
                "u2": next_id(),
            },
        )
        quota_db.session.flush()

        quota.load()

        cfg = quota.get_config()
        assert [cfg_value(cfg, n) for n in DEFAULTS] == [500, 4, 300, 50]
        assert check(guild_id, next_id()) == "limited"
        assert check(next_guild_id(), next_id()) == "ok", "昨天的用量不算進今天"

    def test_load_counts_today_calls_for_global_limit(self, quota_db):
        from starlib.ai_chat import quota

        quota.set_config(**config(daily_call_limit=3))
        pacific_today = nowtz().astimezone(PACIFIC).date()
        quota_db.session.execute(
            text("INSERT INTO ai_chat.ai_key_usage_daily (day, calls) VALUES (:yesterday, 99), (:today, 3)"),
            {"today": pacific_today, "yesterday": pacific_today - timedelta(days=1)},
        )
        quota_db.session.flush()

        quota.load()

        assert check(next_guild_id(), next_id()) == "limited"


# ── 被擋次數（真的測試資料庫）─────────────────────────────


def wait_for_limited(guild_id: int, user_id: int, expected: int) -> int:
    deadline = time.monotonic() + 3
    value = None
    while time.monotonic() < deadline:
        with real_sqldb.engine.connect() as conn:
            row = usage_row(conn, nowtz().date(), guild_id, user_id)
        value = None if row is None else row["limited"]
        if value == expected:
            return value
        time.sleep(0.05)
    return value


class TestLimitedCount:
    def test_each_blocked_check_adds_one_limited(self, quota_rows):
        from starlib.ai_chat import quota

        guild_id, user_id = next_guild_id(), next_id()
        quota_rows.append(guild_id)
        quota.set_config(**config(per_minute_limit=1))

        assert check(guild_id, user_id) == "ok"
        assert check(guild_id, user_id) == "limited"
        assert check(guild_id, user_id) == "limited"

        assert wait_for_limited(guild_id, user_id, 2) == 2

    def test_guild_token_block_also_counts(self, quota_rows):
        from starlib.ai_chat import quota

        guild_id, user_id = next_guild_id(), next_id()
        quota_rows.append(guild_id)
        quota.set_config(**config(daily_token_limit=10))
        quota.record(guild_id, next_id(), 10, count_call=True)

        assert check(guild_id, user_id) == "limited"

        assert wait_for_limited(guild_id, user_id, 1) == 1


# ── 管線 ──────────────────────────────────────────────────


def handle(bot, message) -> bool:
    from starDiscord.ai_chat.pipeline import handle_message

    return asyncio.run(handle_message(bot, message))


def mention_in_new_guild(bot, enable_ai, quota_rows, user_id: int | None = None):
    guild = make_guild(bot)
    enable_ai(guild.id)
    quota_rows.append(guild.id)
    channel = make_channel(guild)
    member = make_member(guild, user_id=user_id)
    return make_message(channel, member, f"{bot.user.mention} 你好", mentions=[bot.user]), channel


class TestPipeline:
    def test_user_over_limit_in_another_guild_gets_hourglass_and_no_reply(self, bot, model, enable_ai, quota_rows):
        from starlib.ai_chat import quota

        quota.set_config(**config(per_minute_limit=1))
        user_id = next_id()
        first, _ = mention_in_new_guild(bot, enable_ai, quota_rows, user_id)
        second, channel = mention_in_new_guild(bot, enable_ai, quota_rows, user_id)

        assert handle(bot, first) is Handling.RESPONDED
        first.reply.assert_awaited_once()

        assert handle(bot, second) is Handling.RESPONDED

        second.add_reaction.assert_awaited_once_with("⏳")
        second.reply.assert_not_awaited()
        channel.send.assert_not_awaited()
        assert len(model.calls) == 1

    def test_global_call_limit_gives_hourglass_in_every_guild(self, bot, model, enable_ai, quota_rows):
        from starlib.ai_chat import quota

        seed_guild = next_guild_id()
        quota_rows.append(seed_guild)
        quota.record(seed_guild, None, 0, count_call=True)
        quota.set_config(**config(daily_call_limit=1))

        for _ in range(2):
            msg, channel = mention_in_new_guild(bot, enable_ai, quota_rows)

            assert handle(bot, msg) is Handling.RESPONDED

            msg.add_reaction.assert_awaited_once_with("⏳")
            msg.reply.assert_not_awaited()
        assert model.calls == []

    def test_reply_records_usage(self, bot, model, enable_ai, quota_rows):
        msg, _ = mention_in_new_guild(bot, enable_ai, quota_rows)

        handle(bot, msg)

        with real_sqldb.engine.connect() as conn:
            row = usage_row(conn, nowtz().date(), msg.guild.id, msg.author.id)
        assert row is not None
        assert row["calls"] == 1
        assert row["tokens"] > 0
