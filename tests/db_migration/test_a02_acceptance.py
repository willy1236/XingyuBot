"""A-02 database contract, exercised on real migrated PostgreSQL tables."""

from hashlib import sha256
from json import dumps

import pytest
from sqlalchemy.exc import IntegrityError

from migrations import BASELINE_REVISION
from tests.db_migration import helpers as migration
from tests.guild_features.acceptance_data import GUILD, OTHER_GUILD, ROWS, insert
from tests.runtime import harness

#: 建功能設定表的那一版；之後的 migration 不在這條驗收範圍
FEATURE_REVISION = "d826669a7671"


def hash_rows(snapshot):
    return {table: sha256(dumps(rows).encode()).hexdigest() for table, rows in snapshot.items()}


def test_upgrade_creates_only_feature_tables_and_preserves_existing_rows():
    with harness.child_database(seeded=False) as db:
        run = migration.migrate(db, "upgrade", BASELINE_REVISION)
        assert run.returncode == 0, run.tail()
        with db.engine.begin() as conn:
            insert(conn, "server_setting", {"guild_id": GUILD, "voice_time_counter": True})
            insert(
                conn,
                "guild_internal_configs",
                {"guild_id": GUILD, "enable_drive_share": True, "enable_mcserver": False},
            )
        before = hash_rows(migration.snapshot(db.engine))

        run = migration.migrate(db, "upgrade", FEATURE_REVISION)

        assert run.returncode == 0, run.tail()
        after = hash_rows(migration.snapshot(db.engine))
        assert after.keys() - before.keys() == {f"guilds.{table}" for table in ROWS}
        assert {table: after.get(table) for table in before} == before


@pytest.fixture(scope="module")
def upgraded_db():
    with harness.child_database(seeded=False) as db:
        run = migration.migrate(db, "upgrade")
        assert run.returncode == 0, run.tail()
        yield db


@pytest.mark.parametrize(
    ("table", "omit", "invalid", "sqlstate"),
    [
        pytest.param(table, column, {}, "23502", id=f"{table}-missing-{column}")
        for table, row in ROWS.items()
        for column in row
    ]
    + [
        pytest.param(table, None, {column: ""}, "23514", id=f"{table}-empty-{column}")
        for table, columns in {
            "keyword_guard": ("pattern", "strict_pattern", "warning_text", "timeout_reason"),
            "nickname_role": ("pattern",),
            "birthday_message": ("message",),
            "info_vpn": ("content",),
        }.items()
        for column in columns
    ]
    + [
        pytest.param("birthday_message", None, {column: value}, "23514", id=f"birthday-{column}-{value}")
        for column, invalid_values in {"month": (0, 13), "day": (0, 32), "hour": (-1, 24), "minute": (-1, 60)}.items()
        for value in invalid_values
    ]
    + [
        pytest.param("keyword_guard_role", None, {"mode": "unknown"}, "23514", id="role-invalid-mode"),
        pytest.param("keyword_guard_role", None, {"guild_id": OTHER_GUILD}, "23503", id="role-without-parent"),
    ],
)
def test_database_rejects_invalid_feature_row(upgraded_db, table, omit, invalid, sqlstate):
    assert migration.table_exists(upgraded_db.engine, f"guilds.{table}"), f"Migration did not create guilds.{table}"
    row = ROWS[table] | invalid
    if omit is not None:
        del row[omit]
    with upgraded_db.engine.connect() as conn, conn.begin() as transaction:
        if table == "keyword_guard_role":
            insert(conn, "keyword_guard", ROWS["keyword_guard"])
        with pytest.raises(IntegrityError) as rejected, conn.begin_nested():
            insert(conn, table, row)
        assert rejected.value.orig.sqlstate == sqlstate
        transaction.rollback()
