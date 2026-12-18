"""A-02 項目：啟動 log 的功能清單，以及驗收測試沒有逐欄斷言的查詢回傳內容。"""

import pytest

from tests.guild_features.acceptance_data import (
    CHANNEL,
    GUILD,
    JAIL_CHANNEL,
    MEMBER,
    OTHER_GUILD,
    ROLE,
    ROWS,
    STRICT_ROLE,
    insert,
)
from tests.runtime import harness

FEATURE_LOG = "伺服器功能"


@pytest.fixture
def settings_db():
    with harness.child_database() as db:
        yield db


def write_all_features(db):
    with db.engine.begin() as conn:
        for table, row in ROWS.items():
            insert(conn, table, row)
        insert(conn, "keyword_guard_role", ROWS["keyword_guard_role"] | {"role_id": STRICT_ROLE, "mode": "strict"})
        insert(conn, "role_divider", ROWS["role_divider"] | {"guild_id": OTHER_GUILD})


def startup_line(db, **env):
    run = harness.launch("main", harness.child_env(db, **env), fake="discord-login", timeout=60)
    line = run.log_line(FEATURE_LOG)
    assert line, run.tail()
    assert "MARKER discord-login " in run.output, run.tail()
    return line, run


def test_startup_log_without_rows_reports_zero_and_env_switches_off(settings_db):
    line, _ = startup_line(settings_db)

    assert "關鍵字防制 0" in line and "生日訊息 0" in line and "VPN 說明 0" in line
    assert "人數紀錄 關" in line and "悄悄話轉發 關" in line and "彩蛋 關" in line


def test_startup_log_with_rows_counts_guilds_reports_env_features_and_prints_no_id(settings_db):
    write_all_features(settings_db)

    line, run = startup_line(
        settings_db,
        USER_COUNT_RECORDING="true",
        TWITCH_WHISPER_CHANNEL_ID=str(CHANNEL),
        EASTER_EGG_BOT_ID=str(MEMBER),
        EASTER_EGG_FOOTER="Fake footer",
    )

    assert "關鍵字防制 1" in line and "分隔線 2" in line and "懲戒集中營 1" in line and "VPN 說明 1" in line
    assert "人數紀錄 開" in line and "悄悄話轉發 開" in line and "彩蛋 開" in line
    ids = [GUILD, OTHER_GUILD, ROLE, STRICT_ROLE, CHANNEL, JAIL_CHANNEL, MEMBER]
    assert not any(str(value) in run.output for value in ids), run.tail()
    assert "Fake network instructions" not in run.output and "Fake warning" not in run.output


def test_queries_return_role_groups_divider_lists_vpn_and_birthday_time(settings_db):
    write_all_features(settings_db)

    harness.snippet(
        f"""
        from starlib import guild_features as features

        features.load(init('SCRIPT').db)

        guard = features.keyword_guard({GUILD})
        assert guard.exempt_role_ids == frozenset({{{ROLE}}})
        assert guard.strict_role_ids == frozenset({{{STRICT_ROLE}}})
        assert features.role_divider({GUILD}) == {ROLE}
        assert features.role_divider({OTHER_GUILD}) == {ROLE}
        assert features.role_count_default({GUILD}) == ({MEMBER},)
        assert features.role_count_default({OTHER_GUILD}) == ()
        assert features.info_vpn({GUILD}) == 'Fake network instructions'
        assert features.info_vpn({OTHER_GUILD}) is None
        (birthday,) = features.birthdays()
        assert (birthday.guild_id, birthday.channel_id) == ({GUILD}, {CHANNEL})
        assert (birthday.month, birthday.day, birthday.hour, birthday.minute) == (10, 16, 8, 30)
        """,
        harness.child_env(settings_db),
    )
