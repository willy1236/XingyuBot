"""B-01 驗收測試的共用工具：只透過 `scripts/db_migrate.py` 與 Alembic API 觀察行為。"""

from __future__ import annotations

import json
import re
import secrets
import textwrap
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlmodel import SQLModel

from starlib.database.postgresql.schemas import Base
from tests.runtime.harness import ROOT, ChildDB, Run, child_database, child_env, run_python

VERSIONS = ROOT / "migrations" / "versions"
VERSION_TABLE = "alembic_version"

__all__ = ["ROOT", "ChildDB", "child_database", "child_env", "run_python"]


def migrate(db: ChildDB | None, *args: str, **env_overrides: str | None) -> Run:
    """以子 process 執行包裝入口；`db=None` 時資料庫設定完全由 env_overrides 提供。"""
    env = child_env(db, **env_overrides)
    return run_python([str(ROOT / "scripts" / "db_migrate.py"), *args], env, timeout=180)


def run_with_injection(db_env: dict[str, str | None], injection: str, *args: str, tmp: Path) -> Run:
    """先執行 `injection`（在 import 完 model 之後修改 metadata，模擬維護者改了 model），再以包裝入口的參數執行。

    暫時 model 只存在於這個子 process，不寫進 repo。
    """
    runner = tmp / f"inject_{secrets.token_hex(3)}.py"
    runner.write_text(
        "import runpy, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from sqlalchemy import Column, Integer, Table\n"
        "from sqlmodel import SQLModel\n"
        "import starlib.database.postgresql.models\n"
        "import starlib.database.postgresql.schemas\n"
        f"{textwrap.dedent(injection)}\n"
        f"target = {str(ROOT / 'scripts' / 'db_migrate.py')!r}\n"
        "sys.argv = [target, *sys.argv[1:]]\n"
        "runpy.run_path(target, run_name='__main__')\n",
        encoding="utf-8",
    )
    return run_python([str(runner), *args], child_env(None, **db_env), timeout=180)


def missing_database_env(db: ChildDB) -> dict[str, str | None]:
    """指向一個不存在的資料庫：任何真的去連它的行為都會失敗。"""
    return {**db.env(), "DB_NAME": f"{db.name}_absent_{secrets.token_hex(3)}_test"}


def all_metadata_tables() -> list:
    return [*SQLModel.metadata.sorted_tables, *Base.metadata.sorted_tables]


def create_all_database(engine: Engine) -> None:
    """乙庫：只靠 model 的 create_all 建出來的結構。"""
    schemas = {t.schema for t in all_metadata_tables() if t.schema}
    with engine.begin() as conn:
        for schema in sorted(schemas):
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    SQLModel.metadata.create_all(engine)
    Base.metadata.create_all(engine)


def version_tables(engine: Engine) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT schemaname, tablename FROM pg_tables WHERE tablename = :n"), {"n": VERSION_TABLE}
        ).all()
    return [(s, t) for s, t in rows]


def current_versions(engine: Engine) -> list[str]:
    out: list[str] = []
    with engine.connect() as conn:
        for schema, table in version_tables(engine):
            out += [r[0] for r in conn.execute(text(f'SELECT version_num FROM "{schema}"."{table}"'))]
    return out


def snapshot(engine: Engine, *, exclude: frozenset[str] = frozenset()) -> dict[str, list[str]]:
    """每張表（版本表與 exclude 除外）的全部列內容，用來比對前後是否一致。"""
    with engine.connect() as conn:
        tables = conn.execute(
            text(
                "SELECT schemaname, tablename FROM pg_tables "
                "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2"
            )
        ).all()
        result = {}
        for schema, table in tables:
            if table == VERSION_TABLE or f"{schema}.{table}" in exclude:
                continue
            rows = conn.execute(text(f'SELECT row_to_json(t)::text FROM "{schema}"."{table}" t')).scalars().all()
            result[f"{schema}.{table}"] = sorted(rows)
    return result


def table_exists(engine: Engine, qualified: str) -> bool:
    with engine.connect() as conn:
        return conn.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": qualified}).scalar_one()


def column_exists(engine: Engine, schema: str, table: str, column: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = :t AND column_name = :c"
                ),
                {"s": schema, "t": table, "c": column},
            ).scalar_one()
        )


def signature_diff(a: dict, b: dict) -> str:
    keys = sorted(set(a) | set(b))
    diff = {k: {"upgrade": a.get(k), "create_all": b.get(k)} for k in keys if a.get(k) != b.get(k)}
    return json.dumps(diff, ensure_ascii=False, indent=1, default=str)[:4000]


@contextmanager
def probe_migration(upgrade_sql: str, down_revision: str) -> Iterator[str]:
    """在 migrations/versions 暫放一個接在 down_revision 後面的 migration，結束時刪除；回傳它的 revision。"""
    rev = "b01probe" + secrets.token_hex(3)
    VERSIONS.mkdir(parents=True, exist_ok=True)
    path = VERSIONS / f"{rev}_probe.py"
    path.write_text(
        f'"""probe"""\n'
        "from alembic import op\n"
        f"revision = {rev!r}\n"
        f"down_revision = {down_revision!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n\n\n"
        "def upgrade():\n"
        + "".join(f"    op.execute({stmt!r})\n" for stmt in upgrade_sql.split(";") if stmt.strip())
        + "\n\ndef downgrade():\n    pass\n",
        encoding="utf-8",
    )
    try:
        yield rev
    finally:
        path.unlink(missing_ok=True)


def version_files() -> set[Path]:
    return set(VERSIONS.glob("*.py")) if VERSIONS.exists() else set()


@contextmanager
def new_version_files() -> Iterator[Callable[[], list[Path]]]:
    """區塊內呼叫回傳的函式取得新產生的 migration 檔；結束時刪除（revision 的產物不留在 repo）。"""
    before = version_files()
    try:
        yield lambda: sorted(version_files() - before)
    finally:
        for path in version_files() - before:
            path.unlink(missing_ok=True)


def op_calls(source: str) -> list[str]:
    """migration 檔 upgrade() 內的 `op.<name>(` 呼叫名稱。"""
    body = source.split("def upgrade", 1)[-1].split("def downgrade", 1)[0]
    return re.findall(r"\bop\.(\w+)\(", body)
