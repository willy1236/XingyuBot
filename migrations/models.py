"""匯入所有定義資料表的模組，並回傳兩個 metadata；新增定義資料表的模組時加在這裡。"""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlmodel import SQLModel

import starlib.database.postgresql.models  # noqa: F401
import starlib.database.postgresql.rpg  # noqa: F401
from starlib.database.postgresql.schemas import Base

METADATA: list[MetaData] = [SQLModel.metadata, Base.metadata]
