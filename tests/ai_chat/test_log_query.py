"""A-09：對話紀錄的查詢函式（`starlib.ai_chat.log` 的 `list_page`、`get`、`mark_reply_deleted`）。

紀錄以 SQL 寫進 `ai_chat.ai_message_log`（A-04 的資料設計），`log` 的 DB 換成 `repo`，測完 rollback。
`list_page` 照 `twitch_enforcement.list_page`：每頁 `PAGE_SIZE` 筆，多讀一筆判斷下一頁，只取 30 天內，新到舊。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from starlib.utils import nowtz
from tests.ai_chat.fakes import next_guild_id, next_id


@pytest.fixture
def db(repo, monkeypatch, real_log):
    from starlib.ai_chat import log

    monkeypatch.setattr(log, "sqldb", repo, raising=False)
    return repo


def add_log(repo, *, guild_id=None, user_id=None, days_ago: float = 0, reply: bool = True) -> int:
    row = repo.session.execute(
        text(
            "INSERT INTO ai_chat.ai_message_log (at, guild_id, channel_id, kind, trigger_message_id, trigger_author_id, "
            "trigger_content, reply_message_id, reply_content, outcome) "
            "VALUES (:at, :g, :c, 'reply', :tm, :u, '你好', :rm, :rc, :outcome) RETURNING id"
        ),
        {
            "at": nowtz() - timedelta(days=days_ago),
            "g": guild_id or next_guild_id(),
            "c": next_id(),
            "tm": next_id(),
            "u": user_id or next_id(),
            "rm": next_id() if reply else None,
            "rc": "你好呀" if reply else None,
            "outcome": "replied" if reply else "limited",
        },
    ).scalar_one()
    repo.session.flush()
    return row


def ids(rows) -> list[int]:
    return [r.id for r in rows]


class TestListPage:
    def test_newest_first(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        older = add_log(db, guild_id=guild, days_ago=2)
        newest = add_log(db, guild_id=guild, days_ago=0)
        middle = add_log(db, guild_id=guild, days_ago=1)

        assert ids(log.list_page(db.session, guild_id=guild)) == [newest, middle, older]

    def test_no_filter_lists_every_guild(self, db):
        from starlib.ai_chat import log

        db.session.execute(text("DELETE FROM ai_chat.ai_message_log"))
        a = add_log(db, days_ago=1)
        b = add_log(db, days_ago=0)

        assert ids(log.list_page(db.session)) == [b, a]

    def test_filter_by_guild(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        mine = add_log(db, guild_id=guild)
        add_log(db)

        assert ids(log.list_page(db.session, guild_id=guild)) == [mine]

    def test_filter_by_user_is_trigger_author(self, db):
        from starlib.ai_chat import log

        user = next_id()
        first = add_log(db, user_id=user, days_ago=1)
        second = add_log(db, user_id=user)
        add_log(db)

        assert ids(log.list_page(db.session, user_id=user)) == [second, first]

    def test_filter_by_guild_and_user(self, db):
        from starlib.ai_chat import log

        guild, user = next_guild_id(), next_id()
        both = add_log(db, guild_id=guild, user_id=user)
        add_log(db, guild_id=guild)
        add_log(db, user_id=user)

        assert ids(log.list_page(db.session, guild_id=guild, user_id=user)) == [both]

    def test_only_within_30_days(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        recent = add_log(db, guild_id=guild, days_ago=29)
        add_log(db, guild_id=guild, days_ago=31)

        assert ids(log.list_page(db.session, guild_id=guild)) == [recent]

    def test_reads_one_extra_row_and_offset_pages(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        size = log.PAGE_SIZE
        created = [add_log(db, guild_id=guild, days_ago=(size - i) / 1000) for i in range(size + 1)]
        newest_first = list(reversed(created))

        first = log.list_page(db.session, guild_id=guild)
        second = log.list_page(db.session, guild_id=guild, offset=size)

        assert ids(first) == newest_first, "多讀一筆（PAGE_SIZE + 1）讓呼叫端判斷有沒有下一頁"
        assert ids(second) == newest_first[size:]


class TestGet:
    def test_existing(self, db):
        from starlib.ai_chat import log

        log_id = add_log(db)

        row = log.get(log_id)

        assert row is not None and row.id == log_id

    def test_missing_is_none(self, db):
        from starlib.ai_chat import log

        assert log.get(2**62) is None

    def test_older_than_30_days_is_none(self, db):
        from starlib.ai_chat import log

        assert log.get(add_log(db, days_ago=31)) is None


class TestMarkReplyDeleted:
    def test_sets_reply_deleted_at(self, db):
        from starlib.ai_chat import log

        log_id = add_log(db)
        before = nowtz()

        log.mark_reply_deleted(log_id)

        at = db.session.execute(
            text("SELECT reply_deleted_at FROM ai_chat.ai_message_log WHERE id = :id"), {"id": log_id}
        ).scalar_one()
        assert at is not None
        assert before - timedelta(seconds=2) <= at <= nowtz() + timedelta(seconds=2)

    def test_other_rows_untouched(self, db):
        from starlib.ai_chat import log

        target, other = add_log(db), add_log(db)

        log.mark_reply_deleted(target)

        at = db.session.execute(
            text("SELECT reply_deleted_at FROM ai_chat.ai_message_log WHERE id = :id"), {"id": other}
        ).scalar_one()
        assert at is None
