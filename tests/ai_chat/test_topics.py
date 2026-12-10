"""A-22：話題收攏與分析（`starlib.ai_chat.topics.run_once`、`purge_expired`）。

走真的測試資料庫（`run_once` 在 thread 用全域 `sqldb`）；每個測試開始前清空對話紀錄與話題表。
分析模型以 FunctionModel 替換 `memory_model()`；時間用 `Clock` 替換 `topics.nowtz` 與 `time.monotonic`。

不能自動測：分析結果的品質（是否解決、糾正、不滿、類別與摘要的判斷），以及模型是否真的不在摘要寫出名稱以外的個資。
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic_ai.exceptions import (
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelRateLimitError,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import text

from starlib import sqldb
from tests.ai_chat.analytics import Clock
from tests.ai_chat.fakes import next_guild_id, next_id, patch_seam
from tests.ai_chat.topic_data import insert_log, insert_topic

RESULT = {"resolved": "yes", "corrected": False, "dissatisfied": False, "category": "none", "summary": "問了開台通知"}


class Analyzer:
    """分析模型替身：`result` 是下次要回的欄位，`error` 非 None 時改丟它；`prompts` 是每次收到的使用者訊息。"""

    def __init__(self):
        self.result = dict(RESULT)
        self.error: BaseException | None = None
        self.response: ModelResponse | None = None
        self.prompts: list[str] = []
        self.instructions: list[str] = []
        self.model = FunctionModel(self._fn)

    def _fn(self, messages, info):
        parts = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, UserPromptPart)]
        self.prompts.append("\n".join(str(p.content) for p in parts))
        self.instructions.append(info.instructions or "")
        if self.error is not None:
            raise self.error
        if self.response is not None:
            return self.response
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, self.result)])


@pytest.fixture
def clean_db():
    def clear():
        with sqldb.engine.begin() as conn:
            conn.execute(text("DELETE FROM ai_chat.ai_message_log"))
            if conn.execute(text("SELECT to_regclass('ai_chat.ai_topic')")).scalar() is not None:
                conn.execute(text("DELETE FROM ai_chat.ai_topic"))

    clear()
    yield
    clear()
    sqldb.release_session()


@pytest.fixture
def env(monkeypatch, clean_db):
    from starlib.ai_chat import memory, model, topics

    analyzer = Analyzer()
    patch_seam(monkeypatch, model, "memory_model", lambda: analyzer.model)
    monkeypatch.setattr(topics, "memory_model", lambda: analyzer.model, raising=False)
    clock = Clock(monkeypatch, topics)
    names: dict[int, list[str]] = {}
    disabled: list[int] = []

    guild = next_guild_id()
    channel = next_id()
    user = next_id()

    def log(minutes_ago: float = 60, *, at=None, **kwargs) -> int:
        kwargs.setdefault("guild_id", guild)
        kwargs.setdefault("channel_id", channel)
        kwargs.setdefault("user_id", user)
        with sqldb.engine.begin() as conn:
            return insert_log(conn, at=at or clock.now() - timedelta(minutes=minutes_ago), **kwargs)

    def run() -> None:
        asyncio.run(topics.run_once(lambda g, u: names.get(u, [])))

    def disable(user_id: int, value: bool = True) -> None:
        memory.set_disabled(user_id, value)
        sqldb.release_session()
        disabled.append(user_id)

    yield SimpleNamespace(
        analyzer=analyzer,
        clock=clock,
        guild=guild,
        channel=channel,
        user=user,
        names=names,
        log=log,
        run=run,
        disable=disable,
        topics=topics,
    )
    for user_id in disabled:
        memory.set_disabled(user_id, False)


def all_topics() -> list[dict]:
    with sqldb.engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM ai_chat.ai_topic ORDER BY started_at, id")).mappings()
        return [dict(r) for r in rows]


def the_topic() -> dict:
    [topic] = all_topics()
    return topic


def topic_ids(*log_ids: int) -> list[int | None]:
    with sqldb.engine.connect() as conn:
        return [
            conn.execute(text("SELECT topic_id FROM ai_chat.ai_message_log WHERE id = :id"), {"id": i}).scalar_one()
            for i in log_ids
        ]


def row_counts() -> list[int]:
    return [t["row_count"] for t in all_topics()]


# ── 切話題 ────────────────────────────────────────────────


@pytest.mark.parametrize(("gap", "expected"), [(1800, [2]), (1801, [1, 1])], ids=["30min", "30min_1s"])
def test_gap_splits_only_beyond_30_minutes(env, gap, expected):
    start = env.clock.now() - timedelta(hours=3)
    env.log(at=start)
    env.log(at=start + timedelta(seconds=gap))

    env.run()

    assert row_counts() == expected


def test_midnight_does_not_split(env):
    midnight = (env.clock.now() - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    env.log(at=midnight - timedelta(minutes=10))
    env.log(at=midnight + timedelta(minutes=10))

    env.run()

    assert row_counts() == [2]


def test_thread_is_separate_from_parent_channel(env):
    thread = next_id()
    a = env.log(60)
    b = env.log(59, channel_id=thread)
    c = env.log(58)

    env.run()

    ids = topic_ids(a, b, c)
    assert ids[0] == ids[2] != ids[1]
    assert sorted(t["channel_id"] for t in all_topics()) == sorted([env.channel, thread])


def test_topic_is_created_only_after_35_minutes(env):
    row = env.log(34)

    env.run()
    assert all_topics() == [] and topic_ids(row) == [None]

    env.clock.advance(minutes=2)
    env.run()

    assert topic_ids(row) == [the_topic()["id"]]


def test_late_written_row_stays_in_its_topic(env):
    start = env.clock.now() - timedelta(minutes=32)
    env.log(at=start)
    env.run()
    assert all_topics() == []

    # 觸發在上一則的 29 分鐘後，回覆花了幾分鐘才寫入
    env.log(at=start + timedelta(minutes=29))
    env.run()
    assert all_topics() == []

    env.clock.advance(minutes=40)
    env.run()
    assert row_counts() == [2]


def test_20_rows_start_a_new_topic(env):
    ids = [env.log(90 - i) for i in range(21)]

    env.run()

    assert row_counts() == [20, 1]
    assert len(set(topic_ids(*ids[:20]))) == 1 and topic_ids(ids[20]) != topic_ids(ids[0])


def test_cut_by_count_waits_5_minutes_after_the_cut(env):
    for i in range(20):
        env.log(30 - i)
    last = env.log(4)

    env.run()
    assert all_topics() == []

    env.clock.advance(minutes=2)
    env.run()

    assert row_counts() == [20]
    assert topic_ids(last) == [None]


def test_late_written_earlier_row_goes_before_the_count_cut(env):
    # 21 則裡第 11 則寫入得晚：切點前的組要等切點後第一則超過 5 分鐘才成立
    for i in range(19):
        env.log(40 - i)
    after = env.log(4)
    env.run()
    assert all_topics() == []

    late = env.log(30.5)
    env.clock.advance(minutes=2)
    env.run()

    assert row_counts() == [20]
    assert topic_ids(late) == [the_topic()["id"]]
    assert topic_ids(after) == [None]


@pytest.mark.parametrize(("last", "expected"), [(180, [8]), (181, [7, 1])], ids=["3h", "over_3h"])
def test_span_beyond_3_hours_starts_a_new_topic(env, last, expected):
    start = env.clock.now() - timedelta(hours=5)
    for minute in (0, 30, 60, 90, 120, 150, 155, last):
        env.log(at=start + timedelta(minutes=minute))

    env.run()

    assert row_counts() == expected


def test_proactive_rows_get_topic_0(env):
    row = env.log(60, kind="proactive")

    env.run()

    assert topic_ids(row) == [0]
    assert all_topics() == [] and env.analyzer.prompts == []


def test_rows_marked_0_before_deploy_are_ignored(env):
    row = env.log(60, topic_id=0)

    env.run()

    assert topic_ids(row) == [0]
    assert all_topics() == [] and env.analyzer.prompts == []


def test_deploy_index_is_declared():
    with sqldb.engine.connect() as conn:
        definition = conn.execute(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ai_message_log_unassigned'")
        ).scalar_one()
    assert "(channel_id, at)" in definition and "WHERE (topic_id IS NULL)" in definition


# ── 結果 ──────────────────────────────────────────────────


def test_topic_result_is_stored(env):
    env.analyzer.result = {**RESULT, "resolved": "no", "corrected": True, "dissatisfied": True, "category": "persona"}
    first = env.log(60, config_version=None)
    second = env.log(50, config_version="v1v1v1v1v1v1")

    env.run()

    topic = the_topic()
    assert (topic["guild_id"], topic["channel_id"]) == (env.guild, env.channel)
    assert topic["ended_at"] - topic["started_at"] == pytest.approx(timedelta(minutes=10), abs=timedelta(seconds=2))
    assert (topic["row_count"], topic["exchange_count"]) == (2, 2)
    assert (topic["config_version"], topic["mixed_version"]) == ("v1v1v1v1v1v1", False)
    assert topic["status"] == "done"
    assert (topic["resolved"], topic["corrected"], topic["dissatisfied"]) == ("no", True, True)
    assert (topic["category"], topic["summary"]) == ("persona", RESULT["summary"])
    assert re.fullmatch(r"[0-9a-f]{12}", topic["analyzer_version"])
    assert topic["analyzed_at"] is not None
    assert topic_ids(first, second) == [topic["id"]] * 2


def test_two_versions_mark_topic_mixed(env):
    env.log(60, config_version=None)
    env.log(59, config_version="aaaaaaaaaaaa")
    env.log(58, config_version="bbbbbbbbbbbb")

    env.run()

    topic = the_topic()
    assert (topic["config_version"], topic["mixed_version"]) == ("aaaaaaaaaaaa", True)


def tool_call(ok: bool) -> dict:
    return {"name": "query_mcserver_status", "args": "{}", "result": "工具回傳的祕密字串", "ok": ok}


@pytest.mark.parametrize(
    ("calls", "resolved", "judged", "expected"),
    [
        ([tool_call(False)], "yes", "knowledge", "tool"),
        ([tool_call(True)], "no", "persona", "tool"),
        ([tool_call(True)], "yes", "knowledge", "knowledge"),
        ([tool_call(True)], "unclear", "other", "other"),
        (None, "no", "knowledge", "knowledge"),
    ],
    ids=["failed_call", "unresolved_with_call", "resolved", "unclear", "no_calls"],
)
def test_tool_category_is_decided_by_code(env, calls, resolved, judged, expected):
    env.analyzer.result = {**RESULT, "resolved": resolved, "category": judged}
    env.log(60, tool_calls=calls)

    env.run()

    assert the_topic()["category"] == expected
    [prompt] = env.analyzer.prompts
    assert "query_mcserver_status" not in prompt and "工具回傳的祕密字串" not in prompt


# ── 送給模型的內容 ────────────────────────────────────────


def test_prompt_has_trigger_reply_and_failure(env):
    env.log(60, content="第一個問題", reply="第一個回答")
    env.log(59, content="第二個問題", reply=None, outcome="error", failure_kind="timeout")

    env.run()

    [prompt] = env.analyzer.prompts
    for expected in ("第一個問題", "第一個回答", "第二個問題", "timeout", "成員甲", "星羽"):
        assert expected in prompt, prompt


def test_safety_blocked_trigger_is_replaced(env):
    env.log(60, content="被擋下的原文", reply=None, outcome="safety_blocked", failure_kind="safety")
    env.log(59, content="正常的話")

    env.run()

    [prompt] = env.analyzer.prompts
    assert "被擋下的原文" not in prompt and "正常的話" in prompt


def test_mentions_and_member_names_are_replaced(env):
    other = next_id()
    env.names[env.user] = ["王大明", "daming_w", "王大明同學"]
    env.names[other] = ["阿華", "明"]
    env.log(60, content="<@123456789012345678> <@!234567890123456789> 阿華明天去 <#345> 找 <@&456> 嗎")
    env.log(59, content="王大明同學說 daming_w 會到", reply="好的王大明", user_id=other)
    env.analyzer.result = {**RESULT, "summary": "王大明問阿華行程 <@123>"}

    env.run()

    [prompt] = env.analyzer.prompts
    for hidden in ("王大明", "daming_w", "阿華", "<@", "<#", "123456789012345678", "同學"):
        assert hidden not in prompt, (hidden, prompt)
    for kept in ("明天去", "某成員", "某頻道", "某身分組", "成員甲", "成員乙"):
        assert kept in prompt, (kept, prompt)
    summary = the_topic()["summary"]
    assert "王大明" not in summary and "阿華" not in summary and "<@" not in summary


def test_round_markers_survive_a_member_named_like_them(env):
    env.names[env.user] = ["星羽", "成員"]
    env.log(60, content="大家都叫我星羽喔", reply="收到")

    env.run()

    [prompt] = env.analyzer.prompts
    assert "大家都叫我星羽喔" not in prompt
    assert "成員甲" in prompt and "星羽" in prompt


def test_each_message_is_capped_at_1000_chars(env):
    env.log(60, content="長" * 3000)

    env.run()

    [prompt] = env.analyzer.prompts
    assert 900 <= prompt.count("長") <= 1000


def test_long_topic_keeps_first_and_latest_rounds_within_4000(env):
    for i in range(20):
        env.log(90 - i, content=f"T{i:02d}" + "長" * 600, reply="好")

    env.run()

    [prompt] = env.analyzer.prompts
    assert len(prompt) <= 4000
    kept = [i for i in range(20) if f"T{i:02d}" in prompt]
    assert kept[0] == 0 and kept[-1] == 19
    assert kept[1:] == list(range(kept[1], 20)), "第一輪之後只留最新的連續輪次"
    [omitted] = re.findall(r"（中間省略 (\d+) 則）", prompt)
    assert int(omitted) == 20 - len(kept) > 0


# ── 排除與略過 ────────────────────────────────────────────


def test_limited_rows_are_not_sent_or_counted(env):
    env.log(60, content="被限流的話", reply=None, outcome="limited")
    env.log(59, content="正常的話")

    env.run()

    assert "被限流的話" not in env.analyzer.prompts[0]
    assert (the_topic()["row_count"], the_topic()["exchange_count"]) == (2, 1)


def test_memory_off_member_is_removed_from_group_topic(env):
    off = next_id()
    env.log(60, content="關閉記憶的人說的", reply="回他的話", user_id=off)
    env.log(59, content="其他人說的")
    env.disable(off)

    env.run()

    [prompt] = env.analyzer.prompts
    assert "關閉記憶的人說的" not in prompt and "回他的話" not in prompt
    assert "其他人說的" in prompt
    assert the_topic()["exchange_count"] == 1


def test_rows_recorded_while_off_stay_excluded(env):
    env.log(60, content="關閉期間的話", excluded=True)
    env.log(59, content="開著時的話", excluded=False)

    env.run()

    assert "關閉期間的話" not in env.analyzer.prompts[0]
    assert the_topic()["exchange_count"] == 1


@pytest.mark.parametrize("reason", ["memory_off", "excluded", "all_limited"])
def test_nothing_to_send_is_skipped_and_next_topic_runs_in_same_round(env, reason):
    other = next_id()
    if reason == "all_limited":
        env.log(120, reply=None, outcome="limited")
    else:
        env.log(120, excluded=True if reason == "excluded" else None)
        if reason == "memory_off":
            env.disable(env.user)
    env.log(60, content="下一個話題", user_id=other)

    env.run()

    first, second = all_topics()
    assert (first["status"], first["exchange_count"], first["resolved"], first["summary"]) == ("skipped", 0, None, None)
    assert second["status"] == "done"
    assert len(env.analyzer.prompts) == 1 and "下一個話題" in env.analyzer.prompts[0]


def test_topic_older_than_log_retention_is_skipped(env):
    env.log(31 * 24 * 60)

    env.run()

    assert the_topic()["status"] == "skipped"
    assert env.analyzer.prompts == []


def test_record_exchange_marks_rows_of_memory_off_members(env, real_log):
    from starlib.ai_chat import log

    def record(user_id: int) -> bool | None:
        trigger = next_id()
        log.record_exchange(
            log.Exchange(
                guild_id=env.guild,
                channel_id=env.channel,
                kind="reply",
                trigger_message_id=trigger,
                trigger_author_id=user_id,
                trigger_content="嗨",
                trigger_at=env.clock.now(),
                reply_message_id=None,
                reply_content=None,
                outcome="error",
            )
        )
        sqldb.release_session()
        with sqldb.engine.connect() as conn:
            return conn.execute(
                text("SELECT analysis_excluded FROM ai_chat.ai_message_log WHERE trigger_message_id = :id"),
                {"id": trigger},
            ).scalar_one()

    off = next_id()
    env.disable(off)

    assert record(off) is True
    assert not record(env.user)


# ── 呼叫次數與用量 ────────────────────────────────────────


def three_topics(env) -> None:
    for minutes in (100, 200, 300):
        env.log(minutes, content=f"話題{minutes}")


def test_one_model_call_per_run_oldest_first(env):
    three_topics(env)

    for expected in (1, 2, 3, 3):
        env.run()
        assert len(env.analyzer.prompts) == expected

    assert [re.search(r"話題(\d+)", p)[1] for p in env.analyzer.prompts] == ["300", "200", "100"]
    assert [t["status"] for t in all_topics()] == ["done"] * 3


def usage_totals() -> tuple:
    with sqldb.engine.connect() as conn:
        return tuple(
            tuple(conn.execute(text(f"SELECT * FROM ai_chat.{table} ORDER BY 1, 2")).all())  # noqa: S608
            for table in ("ai_usage_daily", "ai_key_usage_daily")
        )


def test_analysis_does_not_count_usage(env, real_quota):
    env.log(60)
    before = usage_totals()

    env.run()

    assert len(env.analyzer.prompts) == 1
    assert usage_totals() == before


# ── 失敗與重試 ────────────────────────────────────────────


def rate_limited(retry_after: int | None = None):
    headers = None if retry_after is None else {"retry-after": str(retry_after)}
    return ModelHTTPError.for_category(ModelRateLimitError, status_code=429, model_name="m", headers=headers)


def test_429_does_not_count_and_is_retried_next_round(env):
    env.log(60)
    env.analyzer.error = rate_limited()

    env.run()
    env.run()

    topic = the_topic()
    assert (topic["status"], topic["attempts"], topic["next_attempt_at"]) == ("pending", 0, None)
    assert len(env.analyzer.prompts) == 2


def test_429_with_retry_after_pauses_analysis_but_keeps_grouping(env):
    env.log(100)
    env.analyzer.error = rate_limited(600)
    env.run()
    env.analyzer.error = None

    env.log(60)
    env.clock.advance(minutes=5)
    env.run()

    assert len(env.analyzer.prompts) == 1
    assert len(all_topics()) == 2

    env.clock.advance(minutes=6)
    env.run()
    assert len(env.analyzer.prompts) == 2


def fail_once(env) -> dict:
    env.run()
    return the_topic()


@pytest.mark.parametrize(
    "error",
    [
        ModelTimeoutError("m", "timed out"),
        ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m"),
        ModelHTTPError.for_category(ModelServerError, status_code=500, model_name="m"),
        RuntimeError("boom"),
    ],
    ids=["timeout", "503", "500", "internal"],
)
def test_retryable_failure_backs_off_then_fails_on_fourth(env, error):
    env.log(60)
    env.analyzer.error = error

    for attempt, delay in enumerate((5, 30, 120), start=1):
        topic = fail_once(env)
        assert (topic["status"], topic["attempts"]) == ("pending", attempt)
        assert topic["next_attempt_at"] == pytest.approx(
            env.clock.now() + timedelta(minutes=delay), abs=timedelta(seconds=30)
        )
        env.clock.advance(minutes=delay - 1)
        env.run()
        assert len(env.analyzer.prompts) == attempt, "還沒到期不呼叫"
        env.clock.advance(minutes=2)

    topic = fail_once(env)
    assert (topic["status"], topic["attempts"], topic["summary"]) == ("failed", 4, None)
    env.clock.advance(minutes=24 * 60)
    env.run()
    assert len(env.analyzer.prompts) == 4


def test_unparseable_output_is_retryable(env):
    env.log(60)
    env.analyzer.result = {"resolved": "maybe"}

    topic = fail_once(env)

    assert (topic["status"], topic["attempts"]) == ("pending", 1)
    assert len(env.analyzer.prompts) == 1, "輸出驗證失敗不在同一輪重問"


@pytest.mark.parametrize("kind", ["safety", "context_too_long"])
def test_unretryable_failure_is_failed_at_once(env, kind):
    env.log(60)
    if kind == "safety":
        env.analyzer.response = ModelResponse(
            parts=[], finish_reason="content_filter", provider_details={"finish_reason": "SAFETY"}
        )
    else:
        env.analyzer.error = ModelHTTPError.for_category(
            ModelContextWindowExceededError, status_code=400, model_name="m"
        )

    def safety_events() -> int:
        with sqldb.engine.connect() as conn:
            return conn.execute(text("SELECT count(*) FROM ai_chat.ai_safety_event")).scalar_one()

    before = safety_events()
    env.run()
    env.run()

    assert the_topic()["status"] == "failed"
    assert len(env.analyzer.prompts) == 1
    assert safety_events() == before


# ── 重啟與保留期 ──────────────────────────────────────────


def test_interrupted_analysis_is_picked_up_without_duplicate(env):
    env.log(60)
    env.analyzer.error = asyncio.CancelledError()
    try:
        env.run()
    except asyncio.CancelledError:
        pass
    assert the_topic()["status"] == "pending"

    env.analyzer.error = None
    env.run()
    env.run()

    assert the_topic()["status"] == "done"
    assert len(env.analyzer.prompts) == 2


def test_result_survives_log_purge(env, real_log):
    from starlib.ai_chat import log

    env.log(60)
    env.run()
    env.clock.advance(minutes=31 * 24 * 60)
    with sqldb.engine.begin() as conn:
        conn.execute(text("UPDATE ai_chat.ai_message_log SET at = at - interval '60 days'"))

    log.purge_expired()

    assert the_topic()["summary"] == RESULT["summary"]


def test_topics_are_purged_after_180_days_from_end(env):
    assert env.topics.RETENTION_DAYS == 180
    with sqldb.engine.begin() as conn:
        for days, summary in ((181, "舊"), (179, "新")):
            insert_topic(
                conn,
                ended_at=env.clock.now() - timedelta(days=days),
                started_at=env.clock.now() - timedelta(days=200),
                guild_id=env.guild,
                channel_id=env.channel,
                summary=summary,
            )

    env.topics.purge_expired()

    assert [t["summary"] for t in all_topics()] == ["新"]
