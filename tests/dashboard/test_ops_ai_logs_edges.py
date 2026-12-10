"""營運入口的 AI 對話紀錄頁：驗收測試沒涵蓋的邊界（真實 PostgreSQL，測完 rollback）。"""

from __future__ import annotations

import pytest

from tests.dashboard.test_ops_ai_logs import BASE, add_log, deleted_at, env, owner  # noqa: F401  # fixture

pytestmark = pytest.mark.usefixtures("dashboard_env")

BEYOND_BIGINT = str(2**63)


def test_filter_beyond_bigint_is_empty_not_500(owner, repo):
    add_log(repo)

    r = owner.get(f"{BASE}/logs", params={"guild_id": BEYOND_BIGINT})

    assert r.status_code == 200, r.text
    assert r.json() == {"entries": [], "has_next": False}


def test_log_id_beyond_bigint_is_404(owner):
    r = owner.delete(f"{BASE}/logs/{BEYOND_BIGINT}/reply")

    assert (r.status_code, r.json()["error"]) == (404, "log_not_found")


@pytest.mark.parametrize("value", ["abc", "0", "-1"])
def test_bad_log_id_is_400(owner, value):
    r = owner.delete(f"{BASE}/logs/{value}/reply")

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


def test_negative_offset_is_rejected(owner):
    r = owner.get(f"{BASE}/logs", params={"offset": -1})

    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")


def test_bot_left_guild_is_bot_forbidden_not_bot_not_in_guild(owner, repo, env):
    """bot 已離開伺服器：頻道不在快取，fetch_channel 得到 Missing Access。"""
    from unittest.mock import AsyncMock

    import discord

    from tests.dashboard.test_ops_ai_logs import CHANNEL_GONE, http_error

    log_id = add_log(repo, channel_id=CHANNEL_GONE)
    env.fetch_channel = AsyncMock(side_effect=http_error(discord.Forbidden, 403))

    r = owner.delete(f"{BASE}/logs/{log_id}/reply")

    assert (r.status_code, r.json()["error"]) == (403, "bot_forbidden")
    assert deleted_at(repo, log_id) is None
