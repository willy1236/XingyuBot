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
from tests.dashboard.test_ops_ai_topics import add_topic, topics_db  # noqa: F401  pytest fixtures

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


# ── 統計 ──────────────────────────────────────────────────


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
        ({"version": BASE_A}, {"a1", "a1_mixed", "a2"}),
        ({"category": "tool", "version": BASE_A}, {"a1"}),
    ],
    ids=["base_version", "category_version"],
)
def test_list_filters(owner, versions, params, expected):
    ids = seed_versions(versions)

    assert listed(owner, **params) == {ids[name] for name in expected}


# ── 版本 ──────────────────────────────────────────────────


# ── 單一話題 ──────────────────────────────────────────────
