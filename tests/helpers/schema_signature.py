"""資料庫結構指紋：從 `pg_catalog` 取出每張表（排除版本表）的欄位型別與可空、預設值、索引、主鍵、外鍵、唯一與 CHECK 約束定義。

B-01 與 B-02 的一致性測試共用；實作由 B-01 的實作者補上。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

VERSION_TABLE = "alembic_version"

_SYSTEM_SCHEMAS = "('pg_catalog', 'information_schema', 'pg_toast')"

# 欄位依名稱排序：之後的 migration 以 ADD COLUMN 加欄時，順序會與 create_all 不同，但結構相同
_COLUMNS = f"""
SELECT n.nspname || '.' || c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
       pg_get_expr(d.adbin, d.adrelid), a.attidentity::text, a.attgenerated::text
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
  AND n.nspname NOT IN {_SYSTEM_SCHEMAS} AND c.relname <> '{VERSION_TABLE}'
ORDER BY 1, 2
"""

_INDEXES = f"""
SELECT n.nspname || '.' || c.relname, pg_get_indexdef(i.indexrelid)
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND c.relname <> '{VERSION_TABLE}'
ORDER BY 1, 2
"""

_CONSTRAINTS = f"""
SELECT n.nspname || '.' || c.relname, k.contype::text, k.conname, pg_get_constraintdef(k.oid)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND c.relname <> '{VERSION_TABLE}'
ORDER BY 1, 2, 3
"""

_ENUMS = f"""
SELECT n.nspname || '.' || t.typname, array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
FROM pg_type t
JOIN pg_enum e ON e.enumtypid = t.oid
JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS}
GROUP BY 1 ORDER BY 1
"""


def schema_signature(engine: Engine) -> dict:
    """回傳 `{表: {columns, indexes, constraints}}`，列舉型別以 `enum:<名稱>` 為鍵。"""
    sig: dict[str, dict] = {}
    with engine.connect() as conn:
        for table, *col in conn.execute(text(_COLUMNS)):
            sig.setdefault(table, {"columns": [], "indexes": [], "constraints": []})["columns"].append(tuple(col))
        for table, definition in conn.execute(text(_INDEXES)):
            sig[table]["indexes"].append(definition)
        for table, *con in conn.execute(text(_CONSTRAINTS)):
            sig[table]["constraints"].append(tuple(con))
        for name, labels in conn.execute(text(_ENUMS)):
            sig[f"enum:{name}"] = {"labels": list(labels)}
    return sig
