"""T-01 驗收：`starlib.runtime` 的初始化入口——`database_url` 要蓋過設定的資料庫。

在乾淨的子 process 執行，不受本次 pytest session 已完成的初始化影響。
"""

from __future__ import annotations

from tests.runtime import harness as h


def test_database_url_overrides_the_configured_database():
    with h.child_database() as db:
        h.snippet(
            f"""
            from starlib import sqldb

            rt = init("TEST", database_url={db.dsn!r})
            assert sqldb.engine.url.database == {db.name!r}
            assert rt.db.engine is sqldb.engine
            """,
            h.child_env(None),
        )
