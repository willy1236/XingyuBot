"""成員第一次遇到時附在回覆後的告知。"""

from __future__ import annotations

import logging
from typing import Literal

from sqlalchemy.dialects.postgresql import insert as pg_insert

from starlib.database import AIMemberNotice, sqldb
from starlib.utils import nowtz

NoticeKind = Literal["log_retention", "analysis_retention", "memory_hint"]

#: 依附加順序排列
TEXTS: dict[NoticeKind, str] = {
    "log_retention": "對話紀錄保留 30 天，供管理用途",
    "analysis_retention": "對話內容會整理成分析摘要，保留 180 天",
    "memory_hint": "我記住了，可以用 `/memory` 管理",
}

_log = logging.getLogger(__name__)


def take_notices(user_id: int, candidates: set[NoticeKind]) -> list[str]:
    """回傳該成員從沒看過的告知文字並標記為已看過；查 DB。

    同一成員同時觸發時，靠 `ON CONFLICT DO NOTHING RETURNING` 只讓一方拿到。
    DB 失敗時記 log 並回空串列：告知是附帶資訊，不能擋住回覆；沒寫入的告知下次再附。
    """
    if not candidates:
        return []
    try:
        now = nowtz()
        stmt = (
            pg_insert(AIMemberNotice)
            .values([{"user_id": user_id, "kind": kind, "shown_at": now} for kind in candidates])
            .on_conflict_do_nothing(index_elements=["user_id", "kind"])
            .returning(AIMemberNotice.kind)
        )
        new_kinds = set(sqldb.session.execute(stmt).scalars().all())
        sqldb.commit()
    except Exception:
        sqldb.session.rollback()
        _log.exception("take_notices failed", extra={"user_id": user_id})
        return []
    return [text for kind, text in TEXTS.items() if kind in new_kinds]
