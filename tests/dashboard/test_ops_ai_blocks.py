"""ops console 封鎖端點：超出 DB 欄位範圍的使用者 ID。"""

from __future__ import annotations

import pytest

from tests.dashboard.test_ops_ai_edges import BASE, bot, owner  # noqa: F401  pytest fixtures

pytestmark = pytest.mark.usefixtures("dashboard_env")

# `_parse_id` 放行到 2^64-1，`ai_blocked_user.user_id` 是 signed bigint
BEYOND_BIGINT = [2**63, 2**64 - 1]


@pytest.mark.parametrize("uid", BEYOND_BIGINT)
def test_block_beyond_bigint_is_400(owner, uid):  # noqa: F811
    r = owner.put(f"{BASE}/blocks/{uid}", json={})

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


@pytest.mark.parametrize("uid", BEYOND_BIGINT)
def test_unblock_beyond_bigint_is_204(owner, uid):  # noqa: F811
    assert owner.delete(f"{BASE}/blocks/{uid}").status_code == 204
