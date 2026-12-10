"""bot 還沒 `quota.load()` 時，用量頁讀到的是 DB 的值，不是記憶體預設值。"""

from __future__ import annotations

from sqlalchemy import text

from starlib.utils import nowtz
from tests.dashboard.test_ops_ai_usage import BASE, env, owner, pytestmark  # noqa: F401


def test_config_and_usage_read_the_database_before_bot_loads(owner, repo):  # noqa: F811
    from starlib.ai_chat import quota

    repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_runtime_config (id, daily_token_limit, per_minute_limit, "
            "proactive_cooldown_seconds, daily_call_limit, updated_at) VALUES (1, 111, 2, 3, 300, now())"
        )
    )
    day = nowtz().astimezone(quota.PACIFIC).date()
    repo.session.execute(text("DELETE FROM ai_chat.ai_key_usage_daily WHERE day = :d"), {"d": day})
    repo.session.execute(text("INSERT INTO ai_chat.ai_key_usage_daily (day, calls) VALUES (:d, 7)"), {"d": day})
    repo.session.flush()

    assert owner.get(f"{BASE}/config").json()["daily_call_limit"] == 300
    key = owner.get(f"{BASE}/usage").json()["key_usage"]
    assert (key["calls"], key["limit"]) == (7, 300)
