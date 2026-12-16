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
    def test_filter_by_guild(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        mine = add_log(db, guild_id=guild)
        add_log(db)

        assert ids(log.list_page(db.session, guild_id=guild)) == [mine]

    def test_only_within_30_days(self, db):
        from starlib.ai_chat import log

        guild = next_guild_id()
        recent = add_log(db, guild_id=guild, days_ago=29)
        add_log(db, guild_id=guild, days_ago=31)

        assert ids(log.list_page(db.session, guild_id=guild)) == [recent]
