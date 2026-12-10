"""A-06 用量頁後端：驗收測試沒涵蓋的回應欄位與邊界（共用 test_ops_ai_usage 的假 bot 與 repo）。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from starlib import sclient
from starlib.ai_chat import quota
from starlib.utils import nowtz
from tests.dashboard.test_ops_ai_usage import (  # noqa: F401  (fixture)
    BASE,
    CONFIG,
    DAY,
    GUILD_A,
    USER_1,
    add_usage,
    env,
    owner,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


def test_usage_includes_key_usage_for_pacific_today(owner, repo):
    # env fixture 只清 ai_usage_daily；其他測試在真的測試資料庫留下的 key 呼叫數要另外清
    repo.session.execute(text("DELETE FROM ai_chat.ai_key_usage_daily"))
    repo.session.flush()
    quota.load()
    quota.record(GUILD_A, USER_1, 10, count_call=True)
    quota.record(GUILD_A, None, 10, count_call=True)

    body = owner.get(f"{BASE}/usage", params={"day": DAY.isoformat()}).json()

    assert body["day"] == DAY.isoformat()
    assert body["key_usage"] == {
        "day": nowtz().astimezone(quota.PACIFIC).date().isoformat(),
        "calls": 2,
        "limit": CONFIG["daily_call_limit"],
    }


def test_proactive_row_has_no_name(owner, repo):
    add_usage(repo, DAY, GUILD_A, 0, calls=2, tokens=20, limited=0)

    body = owner.get(f"{BASE}/usage/{GUILD_A}/members", params={"day": DAY.isoformat()}).json()

    assert body["members"] == [{"user_id": "0", "name": None, "calls": 2, "tokens": 20, "limited": 0}]


def test_names_are_null_when_bot_not_ready(owner, repo, monkeypatch):
    add_usage(repo, DAY, GUILD_A, USER_1, calls=1, tokens=10, limited=0)
    monkeypatch.setattr(sclient.bot, "is_ready", lambda: False)

    body = owner.get(f"{BASE}/usage", params={"day": DAY.isoformat()}).json()

    assert body["guilds"][0]["name"] is None


def test_members_guild_id_beyond_bigint_is_empty(owner):
    r = owner.get(f"{BASE}/usage/{2**64 - 1}/members")

    assert r.status_code == 200, r.text
    assert r.json()["members"] == []


def test_put_config_returns_new_config_and_rejects_bool(owner):
    wanted = {**CONFIG, "per_minute_limit": 2}

    r = owner.put(f"{BASE}/config", json=wanted)

    assert (r.status_code, r.json()) == (200, wanted)
    r = owner.put(f"{BASE}/config", json={**CONFIG, "per_minute_limit": True})
    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")
    r = owner.put(f"{BASE}/config", json={**CONFIG, "per_minute_limit": 2**31})
    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")
