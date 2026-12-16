"""T-01 驗收：各進入點啟動時，必須元件失敗就以 exit code 1 結束，log 與 Sentry 寫明原因。"""

from __future__ import annotations

import json

import pytest

from starlib.database import AccessToken, APIType, IdentifierSecret, OAuthClient
from tests.runtime import harness as h

DB_ENTRIES = [
    pytest.param("main", (), id="discord-bot"),
    pytest.param("twitch_main", (), id="twitch-bot"),
    pytest.param("scripts/migrate_identity.py", ("--dry-run",), id="migrate-identity"),
]

DB_FAILED = (r"資料庫|database|\bDB\b", r"連線|連不上|connect")
DISCORD_TOKEN_MISSING = (r"discord", r"token", r"缺|沒有|找不到|未設定|不存在|missing|not found|not configured")
DISCORD_REJECTED = (r"discord", r"登入|log ?in", r"被拒|拒絕|失敗|無效|rejected|failed|invalid")
TWITCH_MISSING = (
    r"twitch",
    r"client[ _]?secret|client[ _]?id|應用程式|憑證",
    r"缺|沒有|找不到|未設定|不存在|missing|not found|not configured",
)
TWITCH_REJECTED = (r"Twitch 應用程式驗證被拒",)


def assert_fatal(run: h.Run, sentry: h.FakeSentry, *patterns: str) -> None:
    assert run.returncode == 1, run.tail()
    assert run.log_line(*patterns), f"log 沒有寫明原因 {patterns}\n{run.tail()}"
    assert sentry.has(*patterns), f"Sentry 沒有寫明原因 {patterns}\n收到：{sentry.texts()}\n{run.tail()}"
    assert "'NoneType' object has no attribute" not in run.output, run.tail()


def marker(run: h.Run, name: str) -> dict:
    prefix = f"MARKER {name} "
    for line in run.output.splitlines():
        if line.startswith(prefix):
            return json.loads(line[len(prefix) :])
    raise AssertionError(f"進入點沒有走到 {name}\n{run.tail()}")


# ── 資料庫 ──────────────────────────────────────────────


@pytest.mark.parametrize(("target", "args"), DB_ENTRIES)
def test_database_on_a_closed_port_exits_1_within_25_to_45_seconds(target, args):
    with h.child_database(seeded=False) as db, h.fake_sentry() as sentry:
        env = h.child_env(db, DB_PORT=str(h.closed_port()), **sentry.env())
        run = h.launch(target, env, *args, timeout=70)

        assert_fatal(run, sentry, *DB_FAILED)
        assert 25 <= run.seconds <= 45, run.tail()


def test_database_never_answering_still_exits_1_within_25_to_45_seconds():
    with h.child_database(seeded=False) as db, h.fake_sentry() as sentry, h.silent_server() as port:
        env = h.child_env(db, DB_HOST="127.0.0.1", DB_PORT=str(port), **sentry.env())
        run = h.launch("main", env, timeout=70)

        assert_fatal(run, sentry, *DB_FAILED)
        assert 25 <= run.seconds <= 45, run.tail()


def test_database_ready_a_few_seconds_late_is_retried_and_startup_continues():
    with h.child_database() as db, h.late_proxy(db.url.host, db.url.port, delay=12) as port:
        env = h.child_env(db, DB_HOST="127.0.0.1", DB_PORT=str(port))
        run = h.launch("main", env, fake="discord-login")

        assert marker(run, "discord-login")["token"] == h.DISCORD_TOKEN


def test_no_database_settings_exits_1_and_names_every_missing_setting():
    with h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(None, **sentry.env()))

        assert run.returncode == 1, run.tail()
        for key in h.DB_KEYS:
            assert run.log_line(key), f"log 沒有寫缺少 {key}\n{run.tail()}"
        assert sentry.events, run.tail()


def test_one_missing_database_setting_is_the_one_named():
    with h.child_database(seeded=False) as db, h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(db, DB_PASSWORD=None, **sentry.env()))

        assert run.returncode == 1, run.tail()
        assert run.log_line("DB_PASSWORD"), run.tail()
        assert not run.log_line("DB_HOST"), f"沒缺的設定不該列為缺少\n{run.tail()}"


def test_missing_bot_code_exits_1_and_names_it():
    with h.child_database() as db, h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(db, BOT_CODE=None, **sentry.env()))

        assert_fatal(run, sentry, r"BOT_CODE")


# ── Discord bot ──────────────────────────────────────────────


def test_missing_discord_token_exits_1_and_says_so():
    with h.child_database() as db, h.fake_sentry() as sentry:
        db.delete_credential(APIType.Discord, h.BOT_CODE, AccessToken)
        run = h.launch("main", h.child_env(db, **sentry.env()), fake="discord-login")

        assert_fatal(run, sentry, *DISCORD_TOKEN_MISSING)


def test_rejected_discord_token_exits_1_and_says_login_was_rejected():
    with h.child_database() as db, h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(db, **sentry.env()), fake="discord-rejected")

        assert_fatal(run, sentry, *DISCORD_REJECTED)


def test_with_required_credentials_the_bot_reaches_login_with_cogs_loaded_and_a_runtime():
    with h.child_database() as db:
        run = h.launch("main", h.child_env(db), fake="discord-login")

        reached = marker(run, "discord-login")
        assert reached["token"] == h.DISCORD_TOKEN
        assert {"command", "owner", "event"} <= set(reached["cogs"]), run.tail()
        assert reached["runtime_db"] == "SQLRepository", run.tail()


def test_missing_optional_credentials_do_not_stop_the_discord_bot():
    optional = [
        (APIType.MCSS, 1, AccessToken),
        (APIType.MCSMANAGER, 1, AccessToken),
        (APIType.Twitter, 1, AccessToken),
        (APIType.CWA, 1, AccessToken),
        (APIType.ApexStatue, 1, AccessToken),
        (APIType.Riot, 1, AccessToken),
        (APIType.Twitch, 1, IdentifierSecret),
    ]
    with h.child_database() as db:
        for source, seq, model in optional:
            db.delete_credential(source, seq, model)
        run = h.launch("main", h.child_env(db), fake="discord-login")

        assert marker(run, "discord-login")["token"] == h.DISCORD_TOKEN


# ── Twitch bot ──────────────────────────────────────────────


def test_missing_twitch_app_client_secret_exits_1_and_says_what_is_missing():
    with h.child_database() as db, h.fake_sentry() as sentry:
        db.delete_credential(APIType.Twitch, 2, OAuthClient)
        run = h.launch("twitch_main", h.child_env(db, **sentry.env()), fake="twitch-reauthorize")

        assert_fatal(run, sentry, *TWITCH_MISSING)


def test_rejected_twitch_app_client_secret_exits_1_and_says_so():
    with h.child_database() as db, h.fake_sentry() as sentry:
        run = h.launch("twitch_main", h.child_env(db, **sentry.env()), fake="twitch-rejected")

        assert_fatal(run, sentry, *TWITCH_REJECTED)


def test_missing_twitch_user_token_starts_reauthorization_instead_of_exiting():
    with h.child_database() as db:
        run = h.launch("twitch_main", h.child_env(db), fake="twitch-reauthorize")

        assert marker(run, "twitch-reauthorize")["runtime_db"] == "SQLRepository", run.tail()


# ── 腳本 ──────────────────────────────────────────────


def test_migrate_identity_on_a_converted_database_still_aborts_with_the_same_message():
    with h.child_database() as db:
        run = h.launch("scripts/migrate_identity.py", h.child_env(db), "--dry-run")

        assert run.returncode == 1, run.tail()
        assert run.log_line("轉換中止", "已經轉換過"), run.tail()


def test_backfill_ticket_lobby_still_runs_against_a_healthy_database():
    with h.child_database() as db:
        run = h.launch("scripts/backfill_ticket_lobby.py", h.child_env(db), "--dry-run")

        assert run.returncode == 0, run.tail()
        assert run.log_line("待回填的私人頻道 0 個，大廳 0 個"), run.tail()


# ── 真的連外部服務 ──────────────────────────────────────────────


@pytest.mark.integration
def test_discord_itself_rejects_an_invalid_token_and_the_bot_exits_1():
    with h.child_database() as db, h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(db, **sentry.env()), fake="online")

        assert_fatal(run, sentry, *DISCORD_REJECTED)


@pytest.mark.integration
def test_twitch_itself_rejects_an_invalid_client_secret_and_the_bot_exits_1():
    with h.child_database() as db, h.fake_sentry() as sentry:
        run = h.launch("twitch_main", h.child_env(db, **sentry.env()), fake="online")

        assert_fatal(run, sentry, *TWITCH_REJECTED)
