"""`starlib.runtime` 代理對特殊方法的轉送：型別宣告為真正物件時，真正物件支援的寫法代理也要支援。"""

from starlib import sqldb
from starlib.database import DBCacheType


def test_sqldb_proxy_forwards_item_access():
    key = DBCacheType.VoiceTimeCounter
    original = sqldb[key]
    try:
        sqldb[key] = [123]
        assert sqldb[key] == [123]
        assert sqldb.cache.raw(key) == [123]
    finally:
        if original is not None:
            sqldb[key] = original
