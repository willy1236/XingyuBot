"""T-01 驗收：各進入點啟動時，必須元件失敗就以 exit code 1 結束，log 與 Sentry 寫明原因。"""

from __future__ import annotations

import json

from starlib.database import AccessToken, APIType, IdentifierSecret, OAuthClient
from tests.runtime import harness as h

# 產品的資料庫重試截止時間是 36 秒、間隔 3 秒；launcher 在子 process 內縮短，斷言跟著縮短後的值走。
# 截止時間從 process 啟動起算（含 import），單次嘗試上限 3 秒（連 127.0.0.1，只有一個位址）。
DB_DEADLINE = 16
DB_RETRY_INTERVAL = 1
DB_ATTEMPT_LIMIT = 3
SHORT_DB_WAIT = {"LAUNCHER_DB_DEADLINE": str(DB_DEADLINE), "LAUNCHER_DB_RETRY_INTERVAL": str(DB_RETRY_INTERVAL)}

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


def assert_retried_until_deadline(run: h.Run) -> None:
    """只看重試階段的時間點，不看子 process 總秒數：啟動、Sentry flush、結束的快慢不影響結果。"""
    phase = marker(run, "database-retry")
    started, ended, attempts = phase["started"], phase["ended"], phase["attempts"]
    detail = f"{phase}\n{run.tail()}"

    assert attempts, detail
    # 期限含啟動時間：產品在每次嘗試結束時決定要不要再試，還趕得上「間隔 + 嘗試上限」才試（兩邊各留 0.5 秒）
    last_retry_decision = DB_DEADLINE - DB_ATTEMPT_LIMIT - DB_RETRY_INTERVAL
    assert all(a["end"] <= last_retry_decision + 0.5 for a in attempts[:-1]), detail
    # 沒有過早放棄：還趕得上下一次嘗試就要重試
    assert attempts[-1]["end"] >= last_retry_decision - 0.5, detail
    # 在期限內結束；啟動本身已超過時，只多花一次嘗試
    assert ended <= max(DB_DEADLINE, started + DB_ATTEMPT_LIMIT) + 2, detail


# ── 資料庫 ──────────────────────────────────────────────


def test_database_on_a_closed_port_exits_1_within_the_retry_deadline():
    with h.child_database(seeded=False) as db, h.fake_sentry() as sentry:
        env = h.child_env(db, DB_HOST="127.0.0.1", DB_PORT=str(h.closed_port()), **SHORT_DB_WAIT, **sentry.env())
        run = h.launch("main", env, timeout=70)

        assert_fatal(run, sentry, *DB_FAILED)
        assert_retried_until_deadline(run)


def test_database_never_answering_still_exits_1_within_the_retry_deadline():
    with h.child_database(seeded=False) as db, h.fake_sentry() as sentry, h.silent_server() as port:
        env = h.child_env(db, DB_HOST="127.0.0.1", DB_PORT=str(port), **SHORT_DB_WAIT, **sentry.env())
        run = h.launch("main", env, timeout=70)

        assert_fatal(run, sentry, *DB_FAILED)
        assert_retried_until_deadline(run)


def test_database_ready_a_few_seconds_late_is_retried_and_startup_continues():
    with h.child_database() as db, h.late_proxy(db.url.host, db.url.port, delay=8) as port:
        env = h.child_env(db, DB_HOST="127.0.0.1", DB_PORT=str(port), **SHORT_DB_WAIT)
        run = h.launch("main", env, fake="discord-login")

        assert marker(run, "discord-login")["token"] == h.DISCORD_TOKEN


def test_no_database_settings_exits_1_and_names_every_missing_setting():
    with h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(None, **sentry.env()))

        assert run.returncode == 1, run.tail()
        for key in h.DB_KEYS:
            assert run.log_line(key), f"log 沒有寫缺少 {key}\n{run.tail()}"
        assert sentry.events, run.tail()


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
