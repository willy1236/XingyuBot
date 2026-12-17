"""資料庫 migration：版本資訊供啟動檢查使用，操作一律走 `scripts/db_migrate.py`。"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent

#: 正式機以 `stamp-baseline` 標記的起點；內容是「空庫建出完整 schema」
BASELINE_REVISION = "0001_baseline"


def alembic_config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@cache
def _script() -> ScriptDirectory:
    return ScriptDirectory.from_config(alembic_config())


def head_revision() -> str:
    head = _script().get_current_head()
    assert head is not None
    return head


def known_revisions() -> frozenset[str]:
    return frozenset(rev.revision for rev in _script().walk_revisions())
