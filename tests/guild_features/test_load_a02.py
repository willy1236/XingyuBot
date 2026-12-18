"""A-02 loading and entry selection through the documented guild feature API."""

from importlib import util

import pytest

from tests.guild_features.acceptance_data import GUILD, OTHER_GUILD, ROWS, STRICT_ROLE, insert
from tests.runtime import harness

FEATURES_MODULE = "starlib.guild_features"


def assert_loader_exists():
    assert util.find_spec(FEATURES_MODULE) is not None, "A-02 guild feature loader is missing"


@pytest.fixture
def settings_db():
    with harness.child_database() as db:
        yield db


def write_all_features(db):
    with db.engine.begin() as conn:
        for table, row in ROWS.items():
            insert(conn, table, row)
        insert(conn, "keyword_guard_role", ROWS["keyword_guard_role"] | {"role_id": STRICT_ROLE, "mode": "strict"})


def test_load_reads_configured_guild_and_empty_guild_stays_disabled(settings_db):
    assert_loader_exists()
    write_all_features(settings_db)

    harness.snippet(
        f"""
        from dataclasses import fields
        import re
        from starlib import guild_features as features

        db = init('SCRIPT').db
        features.load(db)
        queries = (
            features.keyword_guard, features.nickname_role, features.role_divider,
            features.jail, features.role_count_default, features.info_vpn,
        )
        for query in queries:
            assert query({GUILD}) not in (None, ()), query.__name__
            assert query({OTHER_GUILD}) in (None, ()), query.__name__
        assert len(features.birthdays()) == 1

        # The ticket specifies the dataclasses' payload but does not name their fields.
        def dataclass_values(config):
            return [getattr(config, field.name) for field in fields(config)]

        def compiled_patterns(values):
            return {{value.pattern: value for value in values if isinstance(value, re.Pattern)}}

        keyword_values = dataclass_values(features.keyword_guard({GUILD}))
        assert {ROWS["keyword_guard"]["warning_text"]!r} in keyword_values
        assert {ROWS["keyword_guard"]["timeout_reason"]!r} in keyword_values
        keyword = compiled_patterns(keyword_values)
        for pattern in ('^Normal$', '^Strict$'):
            assert keyword[pattern].flags & re.IGNORECASE
        nickname_values = dataclass_values(features.nickname_role({GUILD}))
        assert {ROWS["nickname_role"]["role_id"]!r} in nickname_values
        nickname = compiled_patterns(nickname_values)['^Nickname$']
        assert not nickname.flags & re.IGNORECASE
        assert nickname.search('Nickname') and not nickname.search('nickname')
        jail_values = dataclass_values(features.jail({GUILD}))
        assert {ROWS["jail_config"]["role_id"]!r} in jail_values
        assert {ROWS["jail_config"]["log_channel_id"]!r} in jail_values
        assert {ROWS["jail_config"]["jail_channel_id"]!r} in jail_values
        birthday_values = dataclass_values(next(iter(features.birthdays())))
        assert {ROWS["birthday_message"]["channel_id"]!r} in birthday_values
        assert {ROWS["birthday_message"]["message"]!r} in birthday_values
        """,
        harness.child_env(settings_db),
    )


def test_empty_database_starts_and_exposes_no_feature(settings_db):
    assert_loader_exists()

    harness.snippet(
        f"""
        from starlib import guild_features as features
        init('DISCORD')
        for query in (
            features.keyword_guard, features.nickname_role, features.role_divider,
            features.jail, features.role_count_default, features.info_vpn,
        ):
            assert query({GUILD}) in (None, ()), query.__name__
        assert not features.birthdays()
        """,
        harness.child_env(settings_db),
    )


@pytest.mark.parametrize(
    ("table", "column"),
    [("keyword_guard", "pattern"), ("keyword_guard", "strict_pattern"), ("nickname_role", "pattern")],
)
def test_bad_regex_is_rejected_by_load_and_blocks_discord_startup(settings_db, table, column):
    assert_loader_exists()
    with settings_db.engine.begin() as conn:
        insert(conn, table, ROWS[table] | {column: "["})

    harness.snippet(
        f"""
        from starlib import guild_features
        from starlib.runtime import StartupError
        db = init('SCRIPT').db
        error = raises(StartupError, lambda: guild_features.load(db))
        assert '{GUILD}' in str(error) and '{table}' in str(error), str(error)
        """,
        harness.child_env(settings_db),
    )

    run = harness.launch("main", harness.child_env(settings_db), fake="discord-login", timeout=30)
    assert run.returncode != 0, run.tail()
    assert run.log_line(str(GUILD), table), run.tail()
    assert "MARKER discord-login " not in run.output, run.tail()


def test_reload_replaces_query_results_and_updates_jail_list_in_place(settings_db):
    assert_loader_exists()
    with settings_db.engine.begin() as conn:
        insert(conn, "jail_config", ROWS["jail_config"])

    harness.snippet(
        f"""
        from sqlalchemy import text
        from starlib import guild_features as features, instance

        db = init('SCRIPT').db
        registration_guilds = instance.jail_guilds
        features.load(db)
        assert features.jail({GUILD}) is not None
        assert registration_guilds == [{GUILD}]

        with db.engine.begin() as conn:
            conn.execute(text('UPDATE guilds.jail_config SET guild_id = {OTHER_GUILD} WHERE guild_id = {GUILD}'))
        features.load(db)

        assert features.jail({GUILD}) is None
        assert features.jail({OTHER_GUILD}) is not None
        assert instance.jail_guilds is registration_guilds
        assert registration_guilds == [{OTHER_GUILD}]
        """,
        harness.child_env(settings_db),
    )


@pytest.mark.parametrize(("entry", "loaded"), [("DISCORD", True), ("TEST", True), ("TWITCH", False)])
def test_runtime_entry_loads_guild_settings_only_for_discord_and_test(settings_db, entry, loaded):
    assert_loader_exists()
    with settings_db.engine.begin() as conn:
        insert(conn, "jail_config", ROWS["jail_config"])

    harness.snippet(
        f"""
        from starlib import guild_features, instance

        init({entry!r})

        assert (guild_features.jail({GUILD}) is not None) is {loaded}
        assert ({GUILD} in instance.jail_guilds) is {loaded}
        """,
        harness.child_env(settings_db),
    )
