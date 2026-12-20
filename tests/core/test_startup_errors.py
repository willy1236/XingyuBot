"""啟動錯誤的出口：設定格式錯誤與 bot 執行中的非預期例外，都要走 `runtime.abort`（exit 1、單行 log、Sentry）。"""

import importlib
from unittest.mock import MagicMock

import pytest

from tests.runtime import harness as h


def test_malformed_database_setting_exits_1_with_log_and_sentry():
    with h.fake_sentry() as sentry:
        run = h.launch("main", h.child_env(None, DB_PORT="not-a-port", **sentry.env()))

        assert run.returncode == 1, run.tail()
        assert run.log_line("設定格式錯誤", "DB_PORT"), f"log 沒有寫明格式錯誤的設定\n{run.tail()}"
        assert sentry.has("設定格式錯誤", "DB_PORT"), f"Sentry 沒有收到\n{sentry.texts()}\n{run.tail()}"


def test_malformed_setting_in_runtime_init_exits_1_with_log_and_sentry():
    with h.fake_sentry() as sentry:
        run = h.run_python(
            ["-c", h._PRELUDE + 'init("SCRIPT")'],
            h.child_env(None, DB_PORT="not-a-port", **sentry.env()),
        )

        assert run.returncode == 1, run.tail()
        assert run.log_line("設定格式錯誤", "DB_PORT"), run.tail()
        assert sentry.has("設定格式錯誤", "DB_PORT"), sentry.texts()


@pytest.fixture
def main_module(monkeypatch):
    import bootstrap

    monkeypatch.setattr(bootstrap, "setup_runtime", lambda service: None)
    module = importlib.import_module("main")
    monkeypatch.setattr(module, "get_bus", lambda: MagicMock())
    monkeypatch.setattr(module.sclient, "stop_threads", lambda: None)
    return module


@pytest.fixture
def fake_bot(monkeypatch, main_module):
    from starDiscord import DiscordBot

    monkeypatch.setattr(DiscordBot, "load_all_extensions", lambda self: None)
    monkeypatch.setattr(main_module.sclient.sqldb, "init_cache", lambda: None)
    # run_discord_bot 會設 sclient.bot；先登記原值，測試結束才會還原，不然留下的真 bot 會干擾後面的測試
    monkeypatch.setattr(main_module.sclient, "bot", main_module.sclient.bot)
    abort = MagicMock(side_effect=SystemExit(1))
    monkeypatch.setattr(main_module.runtime, "abort", abort)
    return DiscordBot, abort


def test_unexpected_error_while_the_bot_runs_aborts_with_exit_1(monkeypatch, main_module, fake_bot):
    import discord

    bot_class, abort = fake_bot
    monkeypatch.setattr(bot_class, "run", MagicMock(side_effect=discord.PrivilegedIntentsRequired(0)))

    with pytest.raises(SystemExit) as info:
        main_module.run_discord_bot(MagicMock())

    assert info.value.code == 1
    assert abort.call_count == 1
    assert isinstance(abort.call_args.args[1], discord.PrivilegedIntentsRequired)


def test_failure_reading_the_token_while_starting_the_bot_aborts(monkeypatch, main_module, fake_bot):
    _, abort = fake_bot
    rt = MagicMock()
    rt.db.get_access_token.side_effect = RuntimeError("db gone")

    with pytest.raises(SystemExit):
        main_module.run_discord_bot(rt)

    assert abort.call_count == 1


def test_normal_shutdown_of_the_bot_does_not_abort(monkeypatch, main_module, fake_bot):
    bot_class, abort = fake_bot
    monkeypatch.setattr(bot_class, "run", MagicMock(return_value=None))

    main_module.run_discord_bot(MagicMock())

    abort.assert_not_called()


def test_malformed_json_setting_takes_the_startup_exit():
    with h.fake_sentry() as sentry:
        run = h.launch("twitch_main", h.child_env(None, DASHBOARD_ALLOWED_ORIGINS="invalid-json", **sentry.env()))

        assert run.returncode == 1, run.tail()
        assert run.log_line("設定格式錯誤", "DASHBOARD_ALLOWED_ORIGINS"), run.tail()
        assert sentry.has("設定格式錯誤", "DASHBOARD_ALLOWED_ORIGINS", "startup"), f"{sentry.texts()}\n{run.tail()}"


def test_setting_error_report_does_not_echo_other_settings():
    run = h.launch("main", h.child_env(None, API_WEBSITE="true", AUTH_SERVICE_KEY="s3cret-value"))

    assert run.returncode == 1, run.tail()
    assert run.log_line("設定格式錯誤", "DASHBOARD_FRONTEND_URL"), run.tail()
    assert "s3cret-value" not in run.output, run.tail()
