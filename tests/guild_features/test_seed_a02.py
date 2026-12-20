"""A-02 seed CLI acceptance against a private database."""

from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest
from sqlalchemy import text

from migrations import BASELINE_REVISION
from tests.db_migration import helpers as migration
from tests.guild_features.acceptance_data import GUILD, OTHER_GUILD, ROLE, STRICT_ROLE, insert
from tests.runtime import harness

SCRIPT = harness.ROOT / "scripts" / "seed_guild_features.py"
EXAMPLE = SCRIPT.with_name("guild_features.example.toml")
CONFIG = f"""
[[guild]]
guild_id = {GUILD}
[guild.role_divider]
role_id = {ROLE}
"""


@pytest.fixture
def database():
    with harness.child_database(seeded=False) as db:
        run = migration.migrate(db, "upgrade")
        assert run.returncode == 0, run.tail()
        yield db


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "features.toml"
    assert not path.resolve().is_relative_to(harness.ROOT), "pytest temp directory must be outside the checkout"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def seed(db, config, *, reply=None, dry_run=False, production=False):
    assert SCRIPT.is_file(), "A-02 seed CLI is missing"
    args = [str(SCRIPT), "--config", str(config)]
    if dry_run:
        args.append("--dry-run")
    if reply is not None:
        # Supply terminal input to the published CLI without depending on an unnamed parser or confirmation function.
        args = [
            "-c",
            f"""
import io, runpy, sys
class TerminalInput(io.StringIO):
    def isatty(self):
        return True
sys.stdin = TerminalInput({reply + chr(10)!r})
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
""",
            *args,
        ]
    env = harness.child_env(db, APP_ENV="production" if production else "acceptance-none")
    return harness.run_python(args, env, timeout=30)


def divider_rows(db):
    with db.engine.connect() as conn:
        return conn.execute(text("SELECT guild_id, role_id FROM guilds.role_divider ORDER BY guild_id")).all()


def test_confirmed_seed_is_repeatable_and_leaves_omitted_features_and_other_guilds_alone(database, config):
    assert SCRIPT.is_file(), "A-02 seed CLI is missing"
    with database.engine.begin() as conn:
        insert(conn, "role_divider", {"guild_id": GUILD, "role_id": STRICT_ROLE})
        insert(conn, "role_divider", {"guild_id": OTHER_GUILD, "role_id": STRICT_ROLE})
        insert(conn, "info_vpn", {"guild_id": GUILD, "content": "Existing fake network instructions"})
    before = migration.snapshot(database.engine, exclude=frozenset({"guilds.role_divider"}))

    first = seed(database, config, reply=database.name, production=True)
    assert first.returncode == 0, first.tail()
    assert divider_rows(database) == [(GUILD, ROLE), (OTHER_GUILD, STRICT_ROLE)]
    assert migration.snapshot(database.engine, exclude=frozenset({"guilds.role_divider"})) == before
    assert "Existing fake network instructions" not in first.output
    first_snapshot = migration.snapshot(database.engine)

    second = seed(database, config, reply=database.name, production=True)
    assert second.returncode == 0, second.tail()
    assert migration.snapshot(database.engine) == first_snapshot


def test_dry_run_reports_counts_and_only_correct_database_name_allows_writes(database, config):
    config.write_text(
        CONFIG
        + f"""
[[guild]]
guild_id = {OTHER_GUILD}
[guild.role_divider]
role_id = {STRICT_ROLE}
[guild.info_vpn]
content = "Fake preview network instructions"
""",
        encoding="utf-8",
    )
    before = migration.snapshot(database.engine), migration.current_versions(database.engine)

    preview = seed(database, config, dry_run=True)
    assert preview.returncode == 0, preview.tail()
    assert database.name in preview.output and database.url.host in preview.output, preview.tail()
    assert preview.log_line(r"\brole_divider\b", r"(?<![\w.])2(?![\w.])"), preview.tail()
    assert preview.log_line(r"\binfo_vpn\b", r"(?<![\w.])1(?![\w.])"), preview.tail()
    assert "Fake preview network instructions" not in preview.output, preview.tail()
    assert (migration.snapshot(database.engine), migration.current_versions(database.engine)) == before

    seed(database, config, reply="wrong_test_database")
    assert (migration.snapshot(database.engine), migration.current_versions(database.engine)) == before

    confirmed = seed(database, config, reply=database.name)
    assert confirmed.returncode == 0, confirmed.tail()
    assert divider_rows(database) == [(GUILD, ROLE), (OTHER_GUILD, STRICT_ROLE)]


@pytest.mark.parametrize("reason", ["missing-field", "inside-repo", "behind", "unknown", "no-version"])
def test_seed_refuses_invalid_config_or_production_revision_before_writing(database, config, reason):
    assert SCRIPT.is_file(), "A-02 seed CLI is missing"
    if reason == "missing-field":
        config.write_text(CONFIG.replace(f"role_id = {ROLE}", ""), encoding="utf-8")
    with database.engine.begin() as conn:
        if reason == "behind":
            conn.execute(
                text("UPDATE public.alembic_version SET version_num = :revision"), {"revision": BASELINE_REVISION}
            )
        elif reason == "unknown":
            conn.execute(text("UPDATE public.alembic_version SET version_num = 'a02_test_unknown'"))
        elif reason == "no-version":
            conn.execute(text("DROP TABLE public.alembic_version"))
    before = migration.snapshot(database.engine), migration.current_versions(database.engine)

    if reason == "inside-repo":
        with NamedTemporaryFile(dir=harness.ROOT, prefix="a02-test-", suffix=".toml", delete=False) as inside:
            inside.write(config.read_bytes())
        path = Path(inside.name)
        try:
            run = seed(database, path, reply=database.name, production=True)
        finally:
            path.unlink()
    else:
        run = seed(database, config, reply=database.name, production=True)

    assert run.returncode != 0, run.tail()
    assert (migration.snapshot(database.engine), migration.current_versions(database.engine)) == before


def test_example_is_accepted_by_seed_cli_parser(database, config):
    assert EXAMPLE.is_file(), "A-02 fake TOML example is missing"
    config.write_bytes(EXAMPLE.read_bytes())
    before = migration.snapshot(database.engine)

    run = seed(database, config, dry_run=True)

    assert run.returncode == 0, run.tail()
    assert migration.snapshot(database.engine) == before
