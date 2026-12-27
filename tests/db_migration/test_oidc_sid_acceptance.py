"""加 `oidc_sid` 的 migration 刪掉沒有 sid 的析域登入 session，其他 session 保留。"""

from uuid import uuid4

from sqlalchemy import text

from tests.db_migration import helpers as migration
from tests.runtime import harness

#: 加 oidc_sid 之前的 head
PREVIOUS_REVISION = "8160055e31f6"


def test_upgrade_removes_only_domalyze_login_sessions():
    account_id = uuid4()
    rows = [
        # session_id, discord_user_id, twitch_user_id, account_id, via_domalyze, login_method
        ("discord", "9190000000000014", None, None, False, "discord"),
        ("discord-with-account", "9190000000000015", None, account_id, False, "discord"),
        ("twitch", None, "777", None, False, "twitch"),
        ("domalyze", "9190000000000014", None, account_id, True, "domalyze"),
        ("domalyze-without-discord", None, None, account_id, True, "domalyze"),
    ]
    with harness.child_database(seeded=False) as db:
        run = migration.migrate(db, "upgrade", PREVIOUS_REVISION)
        assert run.returncode == 0, run.tail()
        with db.engine.begin() as conn:
            for row in rows:
                values = dict(zip(("s", "d", "t", "a", "v", "m"), row, strict=True))
                conn.execute(
                    text(
                        "INSERT INTO credentials.dashboard_session (session_id, discord_user_id, twitch_user_id, "
                        "account_id, via_domalyze, login_method, name, created_at, last_used_at) "
                        "VALUES (:s, :d, :t, :a, :v, :m, 'someone', now(), now())"
                    ),
                    values,
                )

        run = migration.migrate(db, "upgrade")

        assert run.returncode == 0, run.tail()
        assert migration.column_exists(db.engine, "credentials", "dashboard_session", "oidc_sid")
        with db.engine.connect() as conn:
            remaining = conn.execute(text("SELECT session_id FROM credentials.dashboard_session")).scalars().all()
        assert sorted(remaining) == ["discord", "discord-with-account", "twitch"]
