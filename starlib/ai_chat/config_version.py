"""設定版本：版本識別碼與版本內容快照。

版本分兩層：全域版本（`base_version`，與伺服器無關的設定），以及再加上伺服器補充說明與是否提供 Minecraft 的完整版本。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select

from starlib.database import AIConfigVersion, sqldb
from starlib.utils import nowtz

_log = logging.getLogger(__name__)

#: 已確定寫進 DB 的版本，不再查
_stored: set[str] = set()


def digest(content: dict) -> str:
    """固定序列化後的 SHA-256 前 12 碼。"""
    text = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def register(base: dict[str, Any], supplement: str | None, serves_mcserver: bool) -> str:
    """回傳完整版本；第一次看到的版本寫入 DB（同步，放 thread）。DB 失敗只記 log，版本照樣回傳。"""
    base_version = digest(base)
    server = {"supplement": supplement, "serves_mcserver": serves_mcserver}
    version = digest({"base_version": base_version, **server})
    if version in _stored:
        return version
    try:
        sqldb.session.execute(
            insert(AIConfigVersion)
            .values(version=version, base_version=base_version, first_seen_at=nowtz(), snapshot={**base, **server})
            .on_conflict_do_nothing(index_elements=["version"])
        )
        sqldb.commit()
    except Exception:
        sqldb.session.rollback()
        _log.exception("config version write failed", extra={"version": version})
    else:
        _stored.add(version)
    return version


def base_versions(session: Session, versions: set[str]) -> dict[str, str]:
    """完整版本 → 全域版本；查不到的版本不在結果裡。"""
    if not versions:
        return {}
    stmt = select(AIConfigVersion.version, AIConfigVersion.base_version).where(
        col(AIConfigVersion.version).in_(versions)
    )
    return dict(session.exec(stmt).all())
