"""
### 模組：資料庫
處理資料庫連線與操作。
"""

from ..runtime import database_proxy
from .postgresql.enums import *
from .postgresql.models import *

#: `starlib.runtime.init()` 之後才可使用
sqldb = database_proxy()
__all__ = [
    "sqldb",
]
