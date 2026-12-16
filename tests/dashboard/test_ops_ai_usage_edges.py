"""A-06 用量頁後端：驗收測試沒涵蓋的回應欄位與邊界（共用 test_ops_ai_usage 的假 bot 與 repo）。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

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
