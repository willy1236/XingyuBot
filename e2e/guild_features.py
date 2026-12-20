"""E2E 用的伺服器功能設定列輔助（任務卡 A-02）。

`FakeDiscord.restart()` 只重建 bot、不重跑 `runtime.init()`，所以載入設定要由這裡做；
要改變指令註冊時，情境接著呼叫 `FakeDiscord.restart()` 與 `sync_commands()`。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, insert
from sqlmodel import SQLModel

from starlib import guild_features

if TYPE_CHECKING:
    from starlib.database.postgresql.client import SQLRepository

Row = dict[str, Any]


def set_features(db: SQLRepository, guild_id: int, **tables: Row | list[Row]) -> None:
    """取代某伺服器在指定資料表（參數名稱即 `guilds` schema 的表名）的設定列，然後重新載入。

    每個值是不含 `guild_id` 的一列（dict）或多列（list）；沒列出的資料表不動，傳空 list 代表刪掉該表的列。
    `keyword_guard` 被取代時，資料庫會連帶刪掉該伺服器的 `keyword_guard_role`。
    """
    unknown = tables.keys() - {name.removeprefix("guilds.") for name in SQLModel.metadata.tables}
    if unknown:
        raise ValueError(f"不是 guilds schema 的資料表：{', '.join(sorted(unknown))}")
    # 外鍵的父表排在子表前面，插入才不會違反外鍵
    ordered = [t for t in SQLModel.metadata.sorted_tables if t.schema == "guilds" and t.name in tables]
    with db.engine.begin() as conn:
        for table in reversed(ordered):
            conn.execute(delete(table).where(table.c.guild_id == guild_id))
        for table in ordered:
            value = tables[table.name]
            rows = [value] if isinstance(value, dict) else value
            if rows:
                conn.execute(insert(table), [{"guild_id": guild_id, **row} for row in rows])
    guild_features.load(db)
