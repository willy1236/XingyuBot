"""A-23：話題統計、篩選、版本清單與內容、單一話題的原始對話。

GET /topics?offset=&guild_id=&category=&version=
GET /topics/stats?guild_id=&version=&compare=
GET /topics/{id}
GET /versions、/versions/{version}

比例由前端以分子（各計數）與分母（`total`，已分析的話題數）算，`total` 為 0 時顯示「—」；後端只回計數。
`compare=true` 是兩版並排用的查詢，不含中途換版本的話題。

不能自動測：統計區、篩選、並排比較與分析器版本提示的畫面，話題頁沒有刪除按鈕（前端另一個 repo）。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import text

from starlib.utils import nowtz
from tests.ai_chat.topic_data import insert_log
from tests.dashboard.test_ops_ai_logs import (  # noqa: F401  pytest fixtures
    BASE,
    CHANNEL,
    GUILD,
    GUILD_GONE,
    USER,
    client_for,
    env,
    owner,
)
from tests.dashboard.test_ops_ai_topics import TOPIC_KEYS, add_topic, topics_db  # noqa: F401  pytest fixtures
from tests.helpers.dashboard_auth import make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

STATS_KEYS = {
    "total",
    "categories",
    "unresolved",
    "corrected",
    "dissatisfied",
    "skipped",
    "failed",
    "analyzer_versions",
}
CATEGORIES = ("none", "tool", "persona", "knowledge", "other")
BASE_A, V_A1, V_A2 = "aaaa00000000", "aaaa11111111", "aaaa22222222"
BASE_B, V_B1 = "bbbb00000000", "bbbb11111111"


@pytest.fixture
def db(topics_db):
    topics_db.session.execute(text("DELETE FROM ai_chat.ai_config_version"))
    topics_db.session.flush()
    return topics_db


def add_version(repo, version: str, base: str, days_ago: float, **snapshot) -> None:
    content = {"persona": f"人格 {base}", "model": "m", "supplement": None, "serves_mcserver": False, **snapshot}
    repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_config_version (version, base_version, first_seen_at, snapshot) "
            "VALUES (:v, :b, :at, CAST(:s AS jsonb))"
        ),
        {"v": version, "b": base, "at": nowtz() - timedelta(days=days_ago), "s": json.dumps(content)},
    )
    repo.session.flush()


@pytest.fixture
def versions(db):
    add_version(db, V_A1, BASE_A, 20, supplement="甲", serves_mcserver=True)
    add_version(db, V_B1, BASE_B, 10)
    add_version(db, V_A2, BASE_A, 5, supplement="乙")
    return db


def stats(client, **params) -> dict:
    r = client.get(f"{BASE}/topics/stats", params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == STATS_KEYS
    assert set(body["categories"]) == set(CATEGORIES)
    return body


def categories(**counts) -> dict:
    return {**dict.fromkeys(CATEGORIES, 0), **counts}


def listed(client, **params) -> set[str]:
    r = client.get(f"{BASE}/topics", params=params)
    assert r.status_code == 200, r.text
    return {e["id"] for e in r.json()["entries"]}


@pytest.mark.parametrize("path", ["/topics/stats", "/topics/1", "/versions", f"/versions/{V_A1}"])
def test_non_owner_is_forbidden(repo, env, path):
    env.owners.clear()

    r = client_for(make_session(repo)).get(f"{BASE}{path}")

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")


# ── 統計 ──────────────────────────────────────────────────


def test_stats_without_topics_are_all_zero(owner, db):
    body = stats(owner)

    assert body == {
        "total": 0,
        "categories": categories(),
        "unresolved": 0,
        "corrected": 0,
        "dissatisfied": 0,
        "skipped": 0,
        "failed": 0,
        "analyzer_versions": [],
    }


def test_stats_count_only_analyzed_topics(owner, db):
    add_topic(db, resolved="no", corrected=True, category="tool", analyzer_version="an0000000001")
    add_topic(db, resolved="unclear", dissatisfied=True, category="persona", analyzer_version="an0000000002")
    add_topic(db, resolved="yes", category="none", analyzer_version="an0000000001")
    add_topic(db, status="skipped")
    add_topic(db, status="failed")
    add_topic(db, status="failed")
    add_topic(db, status="pending")
    add_topic(db, days_ago=181, category="other")

    body = stats(owner)

    assert body["total"] == 3
    assert body["categories"] == categories(none=1, tool=1, persona=1)
    assert (body["unresolved"], body["corrected"], body["dissatisfied"]) == (1, 1, 1)
    assert (body["skipped"], body["failed"]) == (1, 2)
    assert sorted(body["analyzer_versions"]) == ["an0000000001", "an0000000002"]


def seed_versions(db) -> dict[str, str]:
    return {
        name: str(add_topic(db, **kwargs))
        for name, kwargs in {
            "a1": {"config_version": V_A1, "category": "tool"},
            "a1_mixed": {"config_version": V_A1, "category": "persona", "mixed": True},
            "a2": {"config_version": V_A2, "category": "knowledge"},
            "b1": {"config_version": V_B1, "category": "tool", "guild_id": GUILD_GONE},
            "none": {"config_version": None},
        }.items()
    }


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"version": V_A1}, {"a1", "a1_mixed"}),
        ({"version": BASE_A}, {"a1", "a1_mixed", "a2"}),
        ({"version": BASE_B}, {"b1"}),
        ({"guild_id": str(GUILD_GONE)}, {"b1"}),
        ({"category": "tool"}, {"a1", "b1"}),
        ({"category": "tool", "version": BASE_A}, {"a1"}),
        ({"guild_id": str(GUILD), "category": "tool"}, {"a1"}),
    ],
    ids=["full_version", "base_version", "other_base", "guild", "category", "category_version", "guild_category"],
)
def test_list_filters(owner, versions, params, expected):
    ids = seed_versions(versions)

    assert listed(owner, **params) == {ids[name] for name in expected}


def test_stats_follow_guild_and_version(owner, versions):
    seed_versions(versions)

    assert stats(owner, version=BASE_A)["total"] == 3
    assert stats(owner, version=V_A2)["categories"] == categories(knowledge=1)
    assert stats(owner, guild_id=str(GUILD_GONE))["total"] == 1


def test_compare_excludes_mixed_topics(owner, versions):
    seed_versions(versions)

    full = stats(owner, version=V_A1, compare="true")
    base = stats(owner, version=BASE_A, compare="true")

    assert (full["total"], full["categories"]) == (1, categories(tool=1))
    assert (base["total"], base["categories"]) == (2, categories(tool=1, knowledge=1))


def test_bad_guild_filter_is_400(owner, db):
    for path in ("/topics", "/topics/stats"):
        r = owner.get(f"{BASE}{path}", params={"guild_id": "abc"})
        assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


# ── 版本 ──────────────────────────────────────────────────


def test_version_list_has_two_levels_newest_first(owner, versions):
    seed_versions(versions)

    r = owner.get(f"{BASE}/versions")

    assert r.status_code == 200, r.text
    body = r.json()
    assert [g["base_version"] for g in body] == [BASE_B, BASE_A], "全域版本依第一次出現時間新到舊"
    for group in body:
        assert set(group) == {"base_version", "first_seen_at", "topic_count", "versions"}
        assert all(set(v) == {"version", "first_seen_at", "topic_count"} for v in group["versions"])
    a = body[1]
    full = {v["version"]: v for v in a["versions"]}
    assert set(full) == {V_A1, V_A2}
    assert a["first_seen_at"] == full[V_A1]["first_seen_at"], "取底下最早的"
    assert (a["topic_count"], full[V_A1]["topic_count"], full[V_A2]["topic_count"]) == (3, 2, 1)


def test_full_version_content(owner, versions):
    r = owner.get(f"{BASE}/versions/{V_A1}")

    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"version", "base_version", "first_seen_at", "snapshot"}
    assert (body["version"], body["base_version"]) == (V_A1, BASE_A)
    assert (body["snapshot"]["supplement"], body["snapshot"]["serves_mcserver"]) == ("甲", True)


def test_base_version_content_drops_guild_fields(owner, versions):
    r = owner.get(f"{BASE}/versions/{BASE_A}")

    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["version"], body["base_version"]) == (BASE_A, BASE_A)
    assert body["snapshot"] == {"persona": f"人格 {BASE_A}", "model": "m"}


def test_unknown_version_is_404(owner, versions):
    r = owner.get(f"{BASE}/versions/ffffffffffff")

    assert (r.status_code, r.json()["error"]) == (404, "version_not_found")


# ── 單一話題 ──────────────────────────────────────────────


def add_row(repo, topic_id: int, minutes_ago: float, **kwargs) -> str:
    row_id = insert_log(
        repo.session,
        at=nowtz() - timedelta(minutes=minutes_ago),
        guild_id=GUILD,
        channel_id=CHANNEL,
        user_id=USER,
        topic_id=topic_id,
        **kwargs,
    )
    repo.session.flush()
    return str(row_id)


def get_topic(client, topic_id: int) -> dict:
    r = client.get(f"{BASE}/topics/{topic_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == TOPIC_KEYS | {"entries", "expired_count"}
    return body


def test_topic_shows_original_rows_in_order_like_logs(owner, db):
    topic_id = add_topic(db, row_count=2)
    calls = [{"name": "query_mcserver_status", "args": "{}", "result": "x", "ok": True}]
    second = add_row(db, topic_id, 10, content="第二句", outcome="error", reply=None, failure_kind="timeout")
    first = add_row(db, topic_id, 20, content="第一句", tool_calls=calls)
    add_row(db, topic_id + 1000, 15, content="別的話題")

    body = get_topic(owner, topic_id)

    assert [e["id"] for e in body["entries"]] == [first, second], "舊到新"
    assert body["expired_count"] == 0
    logs = {e["id"]: e for e in owner.get(f"{BASE}/logs").json()["entries"]}
    assert body["entries"] == [logs[first], logs[second]]
    assert body["entries"][0]["tool_calls"] == calls
    assert body["entries"][1]["failure_kind"] == "timeout"


@pytest.mark.parametrize("remaining", [1, 0])
def test_expired_rows_are_counted(owner, db, remaining):
    topic_id = add_topic(db, row_count=3, days_ago=1)
    add_row(db, topic_id, 31 * 24 * 60)
    for _ in range(remaining):
        add_row(db, topic_id, 60)

    body = get_topic(owner, topic_id)

    assert len(body["entries"]) == remaining
    assert body["expired_count"] == 3 - remaining
    assert body["summary"] == "摘要"


@pytest.mark.parametrize("case", ["missing", "older_than_180_days"])
def test_topic_not_found(owner, db, case):
    topic_id = add_topic(db, days_ago=181) if case != "missing" else 2**62

    r = owner.get(f"{BASE}/topics/{topic_id}")

    assert (r.status_code, r.json()["error"]) == (404, "topic_not_found")


def test_bad_topic_id_is_400(owner, db):
    r = owner.get(f"{BASE}/topics/abc")

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")
