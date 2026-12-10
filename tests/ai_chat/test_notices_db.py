"""A-04 的 DB 實作：成員第一次遇到時的告知。"""

from __future__ import annotations

import pytest
from sqlmodel import select

from starlib.ai_chat import notices
from starlib.database import AIMemberNotice

USER = 3100000000000000002


@pytest.fixture
def db(monkeypatch, repo):
    monkeypatch.setattr(notices, "sqldb", repo)
    return repo


class TestTakeNotices:
    def test_given_first_time_then_returns_once(self, db):
        assert notices.take_notices(USER, {"log_retention"}) == ["對話紀錄保留 30 天，供管理用途"]
        assert notices.take_notices(USER, {"log_retention"}) == []

    def test_given_both_new_then_fixed_order(self, db):
        texts = notices.take_notices(USER, {"memory_hint", "log_retention"})
        assert texts == ["對話紀錄保留 30 天，供管理用途", "我記住了，可以用 `/memory` 管理"]

    def test_given_retention_seen_then_only_memory_hint(self, db):
        notices.take_notices(USER, {"log_retention"})
        assert notices.take_notices(USER, {"log_retention", "memory_hint"}) == ["我記住了，可以用 `/memory` 管理"]

    def test_given_other_user_then_independent(self, db):
        notices.take_notices(USER, {"log_retention"})
        assert notices.take_notices(USER + 1, {"log_retention"}) == ["對話紀錄保留 30 天，供管理用途"]

    def test_given_no_candidates_then_empty_and_nothing_written(self, db):
        assert notices.take_notices(USER, set()) == []
        assert db.session.exec(select(AIMemberNotice).where(AIMemberNotice.user_id == USER)).all() == []

    def test_given_db_error_then_empty_list(self, db, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(db.session, "execute", broken)
        assert notices.take_notices(USER, {"log_retention"}) == []
