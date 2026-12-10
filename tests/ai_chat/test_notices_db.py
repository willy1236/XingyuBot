"""告知的實作決定（驗收測試 `test_log.py` 沒涵蓋的部分）。"""

from __future__ import annotations

import pytest

from starlib.ai_chat import notices

USER = 3100000000000000002


@pytest.fixture
def db(monkeypatch, repo, real_notices):
    monkeypatch.setattr(notices, "sqldb", repo)
    return repo


def test_given_both_new_then_fixed_order(db):
    texts = notices.take_notices(USER, {"memory_hint", "log_retention"})
    assert texts == ["對話紀錄保留 30 天，供管理用途", "我記住了，可以用 `/memory` 管理"]


def test_given_db_error_then_empty_list(db, monkeypatch):
    """告知是附帶資訊，DB 失敗不能擋住回覆（卡上「風險 / 實作注意」）。"""

    def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(db.session, "execute", broken)
    assert notices.take_notices(USER, {"log_retention"}) == []
