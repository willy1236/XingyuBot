"""資料庫寫入監看：證明一批請求沒有對任何資料表寫入。

在每個資料表上裝 trigger，任何 INSERT／UPDATE／DELETE／TRUNCATE 都記進 `e2e_write_log`（寫入失敗回復時一併消失）。
比起比對整庫快照，這個只要查一張小表，而且連「寫了又刪掉」也抓得到。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlmodel import SQLModel

#: 每個已登入的請求都會更新的欄位（session 的最後使用時間），不算寫入
IGNORED_COLUMNS = {"dashboard_session": ("last_used_at",)}

_SETUP = """
CREATE TABLE e2e_write_log (id bigserial PRIMARY KEY, tbl text NOT NULL, op text NOT NULL);
CREATE FUNCTION e2e_log_write() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO e2e_write_log (tbl, op) VALUES (TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME, TG_OP);
    RETURN NULL;
END $$;
"""
_TEARDOWN = "DROP FUNCTION IF EXISTS e2e_log_write() CASCADE; DROP TABLE IF EXISTS e2e_write_log;"


def _triggers() -> list[str]:
    statements = []
    for i, table in enumerate(sorted(SQLModel.metadata.tables.values(), key=lambda t: t.fullname)):
        name = f'"{table.schema}"."{table.name}"' if table.schema else f'"{table.name}"'
        ignored = IGNORED_COLUMNS.get(table.name)
        if ignored is None:
            events = "INSERT OR UPDATE OR DELETE OR TRUNCATE"
            statements.append(
                f"CREATE TRIGGER e2e_w{i} AFTER {events} ON {name} FOR EACH STATEMENT EXECUTE FUNCTION e2e_log_write()"
            )
            continue
        statements.append(
            f"CREATE TRIGGER e2e_w{i} AFTER INSERT OR DELETE OR TRUNCATE ON {name} "
            "FOR EACH STATEMENT EXECUTE FUNCTION e2e_log_write()"
        )
        strip = "".join(f" - '{c}'" for c in ignored)
        statements.append(
            f"CREATE TRIGGER e2e_u{i} AFTER UPDATE ON {name} FOR EACH ROW "
            f"WHEN ((to_jsonb(OLD){strip}) IS DISTINCT FROM (to_jsonb(NEW){strip})) EXECUTE FUNCTION e2e_log_write()"
        )
    return statements


@dataclass
class WriteWatch:
    """`mark()` 之後到現在發生的寫入：[(資料表, 操作)]。"""

    def mark(self) -> int:
        from starlib import sqldb

        with sqldb.engine.connect() as conn:
            return conn.execute(text("SELECT coalesce(max(id), 0) FROM e2e_write_log")).scalar_one()

    def since(self, mark: int) -> list[tuple[str, str]]:
        from starlib import sqldb

        with sqldb.engine.connect() as conn:
            rows = conn.execute(text("SELECT tbl, op FROM e2e_write_log WHERE id > :m ORDER BY id"), {"m": mark})
            return [(t, o) for t, o in rows]


@contextmanager
def watch_writes():
    from starlib import sqldb

    with sqldb.engine.begin() as conn:
        conn.execute(text(_TEARDOWN))
        conn.execute(text(_SETUP))
        for statement in _triggers():
            conn.execute(text(statement))
    try:
        yield WriteWatch()
    finally:
        with sqldb.engine.begin() as conn:
            conn.execute(text(_TEARDOWN))
