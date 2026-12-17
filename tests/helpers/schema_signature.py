"""資料庫結構指紋：從 `pg_catalog` 取出每張表（排除版本表）的欄位型別與可空、預設值、索引、主鍵、外鍵、唯一與 CHECK 約束定義。

B-01 與 B-02 的一致性測試共用；實作由 B-01 的實作者補上。
"""

from __future__ import annotations

from sqlalchemy.engine import Engine


def schema_signature(engine: Engine) -> dict:
    raise NotImplementedError("B-01 尚未實作")
