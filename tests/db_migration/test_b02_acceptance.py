"""B-02 驗收測試：啟動檢查版本，資料庫升級由維護者執行。"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from sqlalchemy import text

from migrations import BASELINE_REVISION, head_revision
from tests.db_migration import helpers as migration
from tests.helpers.schema_signature import schema_signature
from tests.runtime import harness

NEXT_REVISION = "b02_test_next"
NEXT_TABLE = "public.b02_test_next"
MODEL_ONLY_TABLE = "public.b02_test_model_only"
ADD_MODEL_ONLY_TABLE = """
from sqlalchemy import Column, Integer, Table
from sqlmodel import SQLModel
Table("b02_test_model_only", SQLModel.metadata, Column("id", Integer, primary_key=True), schema="public")
"""


@pytest.fixture
def database():
    with harness.child_database(seeded=False) as db:
        yield db


@pytest.fixture
def next_release(tmp_path):
    # The checked-in migration may be the only revision. Add a real successor in a private copy.
    shutil.copytree(harness.ROOT / "migrations", tmp_path / "migrations", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(harness.ROOT / "alembic.ini", tmp_path)
    (tmp_path / "scripts").mkdir()
    shutil.copy2(harness.ROOT / "scripts" / "db_migrate.py", tmp_path / "scripts")
    (tmp_path / "migrations" / "versions" / f"{NEXT_REVISION}.py").write_text(
        "from alembic import op\n"
        f"revision = {NEXT_REVISION!r}\n"
        f"down_revision = {head_revision()!r}\n"
        "branch_labels = depends_on = None\n\n"
        "def upgrade():\n"
        f"    op.execute('CREATE TABLE {NEXT_TABLE} (id integer PRIMARY KEY)')\n\n"
        "def downgrade():\n"
        f"    op.execute('DROP TABLE {NEXT_TABLE}')\n",
        encoding="utf-8",
    )
    return tmp_path


def migrate(db: harness.ChildDB, *args: str, release: Path | None = None) -> None:
    if release is None:
        run = migration.migrate(db, *args)
    else:
        run = harness.run_python([str(release / "scripts" / "db_migrate.py"), *args], harness.child_env(db))
    assert run.returncode == 0, run.tail()


def start(
    db: harness.ChildDB,
    entry: str,
    *,
    app_env: str = "production",
    release: Path = harness.ROOT,
    model_only_table: bool = False,
) -> harness.Run:
    code = f"""
import logging
import sys

sys.path.insert(0, {str(release)!r})
logging.basicConfig(format="%(levelname)s: %(message)s")

from starlib.runtime import Entry, init

{ADD_MODEL_ONLY_TABLE if model_only_table else ""}
init(Entry[{entry!r}])
"""
    return harness.run_python(["-c", code], harness.child_env(db, APP_ENV=app_env), timeout=45)


def assert_startup_error(run: harness.Run, command: str) -> None:
    assert run.returncode == 1, run.tail()
    assert run.log_line(r"\bStartupError\b", re.escape(command)), run.tail()


def test_create_sqldb_in_production_leaves_model_only_table_missing(database):
    migrate(database, "upgrade")
    code = f"""
import os
from starlib.database.postgresql.client import create_sqldb
{ADD_MODEL_ONLY_TABLE}
create_sqldb(os.environ["B02_DATABASE_URL"])
"""
    run = harness.run_python(
        ["-c", code], harness.child_env(database, APP_ENV="production", B02_DATABASE_URL=database.dsn)
    )

    assert run.returncode == 0, run.tail()
    assert not migration.table_exists(database.engine, MODEL_ONLY_TABLE), run.tail()


@pytest.mark.parametrize("entry", ["DISCORD", "TWITCH", "SCRIPT"])
def test_production_at_head_starts_without_creating_model_only_table(database, entry):
    migrate(database, "upgrade")
    harness.seed_complete(database)
    before = schema_signature(database.engine)

    run = start(database, entry, model_only_table=True)

    assert run.returncode == 0, run.tail()
    assert not migration.table_exists(database.engine, MODEL_ONLY_TABLE), run.tail()
    assert migration.current_versions(database.engine) == [head_revision()]
    assert schema_signature(database.engine) == before


@pytest.mark.parametrize(
    ("entry", "app_env"),
    [("DISCORD", "development"), ("TWITCH", "development"), ("SCRIPT", "development"), ("TEST", "acceptance-none")],
)
def test_nonproduction_starts_and_creates_tables_without_versioning(database, entry, app_env):
    harness.seed_complete(database)

    run = start(database, entry, app_env=app_env, model_only_table=True)

    assert run.returncode == 0, run.tail()
    assert migration.table_exists(database.engine, MODEL_ONLY_TABLE), run.tail()
    assert migration.version_tables(database.engine) == []


@pytest.mark.parametrize("entry", ["DISCORD", "TWITCH"])
def test_production_behind_head_requires_manual_upgrade(database, next_release, entry):
    migrate(database, "upgrade")
    harness.seed_complete(database)
    before = schema_signature(database.engine)

    run = start(database, entry, release=next_release)

    assert migration.current_versions(database.engine) == [head_revision()], run.tail()
    assert not migration.table_exists(database.engine, NEXT_TABLE), run.tail()
    assert schema_signature(database.engine) == before
    assert_startup_error(run, "upgrade")


def test_production_after_rollback_warns_and_accepts_newer_revision(database, next_release):
    migrate(database, "upgrade", release=next_release)
    assert migration.current_versions(database.engine) == [NEXT_REVISION]

    run = start(database, "SCRIPT")

    assert run.returncode == 0, run.tail()
    assert run.log_line(r"^WARNING:", r"revision|version|schema|migration|alembic|版本|升版"), run.tail()
    assert migration.current_versions(database.engine) == [NEXT_REVISION]
    assert migration.table_exists(database.engine, NEXT_TABLE)


@pytest.mark.parametrize(
    ("tables", "command"), [("empty", "upgrade"), ("unrelated", "upgrade"), ("project", "stamp-baseline")]
)
def test_production_without_version_guides_operator_and_leaves_schema_untouched(database, tables, command):
    if tables == "project":
        migration.create_all_database(database.engine)
    elif tables == "unrelated":
        with database.engine.begin() as conn:
            conn.execute(text("CREATE TABLE public.b02_unrelated (id integer PRIMARY KEY)"))
    before = schema_signature(database.engine)

    run = start(database, "SCRIPT")

    assert_startup_error(run, command)
    if command == "upgrade":
        assert not run.log_line(r"\bStartupError\b", r"stamp-baseline"), run.tail()
    assert migration.version_tables(database.engine) == [], run.tail()
    assert schema_signature(database.engine) == before


def test_production_after_stamp_and_upgrade_preserves_existing_data(database, next_release):
    migrate(database, "upgrade", BASELINE_REVISION)
    with database.engine.begin() as conn:
        for schema, table in migration.version_tables(database.engine):
            conn.execute(text(f'DROP TABLE "{schema}"."{table}"'))
        conn.execute(
            text("INSERT INTO guilds.server_setting (guild_id, auto_timeout_enabled) VALUES (:guild_id, true)"),
            {"guild_id": 9100000000000201},
        )

    migrate(database, "stamp-baseline", release=next_release)
    assert migration.current_versions(database.engine) == [BASELINE_REVISION]
    migrate(database, "upgrade", release=next_release)
    assert migration.current_versions(database.engine) == [NEXT_REVISION]
    assert migration.table_exists(database.engine, NEXT_TABLE)

    run = start(database, "SCRIPT", release=next_release)

    assert run.returncode == 0, run.tail()
    with database.engine.connect() as conn:
        rows = conn.execute(text("SELECT guild_id, auto_timeout_enabled FROM guilds.server_setting")).all()
    assert rows == [(9100000000000201, True)]
