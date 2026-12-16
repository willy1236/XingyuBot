"""T-01 驗收：`starlib.runtime` 的公開介面——初始化入口、代理、清單就地填入、`_reset()`。

每個案例在乾淨的子 process 執行，不受本次 pytest session 已完成的初始化影響。
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from starlib import sqldb
from starlib.database import (
    AccessToken,
    APIType,
    DiscordRegistration,
)
from starlib.database.postgresql.models import GuildInternalConfig
from tests.runtime import harness as h

CLIENTS = [
    "mcss_api",
    "mcsm_api",
    "yt_rss",
    "google_api",
    "yt_push",
    "tw_api",
    "twitter_api",
    "rss_hub",
    "cwa_api",
    "apexapi",
    "cli_api",
    "ncdr_rss",
    "riot_api",
]
DRIVE_GUILD, MC_GUILD, REG_GUILD, REG_ROLE = (
    710000000000000001,
    710000000000000002,
    710000000000000003,
    720000000000000001,
)


@pytest.fixture(scope="module")
def db():
    with h.child_database() as database:
        database.add(
            GuildInternalConfig(guild_id=DRIVE_GUILD, enable_drive_share=True, enable_mcserver=False),
            GuildInternalConfig(guild_id=MC_GUILD, enable_drive_share=False, enable_mcserver=True),
            DiscordRegistration(registrations_id=1, guild_id=REG_GUILD, role_id=REG_ROLE),
        )
        yield database


# ── import 時不做 I/O ──────────────────────────────────────────────


@pytest.mark.parametrize("module", ["starlib", "starDiscord", "starServer.bot_website", "main", "twitch_main"])
def test_import_without_database_settings_succeeds_and_opens_no_connection(module):
    h.snippet(
        f"""
        import socket, psycopg
        block_network()
        attempts = []

        def refuse(*a, **k):
            attempts.append("db")
            raise AssertionError("import 時嘗試連資料庫")

        psycopg.connect = refuse
        real_connect = socket.socket.connect

        def connect(self, address):
            attempts.append(address)
            return real_connect(self, address)

        socket.socket.connect = connect

        import importlib
        importlib.import_module({module!r})
        assert attempts == [], attempts
        """,
        h.child_env(None),
    )


# ── 初始化前 ──────────────────────────────────────────────


def test_using_sqldb_before_init_raises_not_initialized_naming_the_database():
    h.snippet(
        """
        from starlib.runtime import NotInitializedError
        from starlib import sqldb, sclient

        for use in (
            lambda: sqldb.engine,
            lambda: sqldb.get_access_token,
            lambda: sclient.sqldb.engine,
            lambda: setattr(sqldb, "engine", None),
            lambda: delattr(sqldb, "engine"),
        ):
            message = str(raises(NotInitializedError, use))
            assert "尚未初始化" in message and "資料庫" in message, message
        """,
        h.child_env(None),
    )


def test_using_any_external_client_before_init_raises_not_initialized_naming_it():
    h.snippet(
        f"""
        from starlib.runtime import NotInitializedError
        import starlib.instance as instance

        for name in {CLIENTS!r}:
            proxy = getattr(instance, name)
            message = str(raises(NotInitializedError, lambda: proxy.anything))
            assert "尚未初始化" in message and name in message, (name, message)
        """,
        h.child_env(None),
    )


def test_database_does_not_initialize_itself_on_first_use():
    """資料庫設定齊全時，取用仍然要拋「尚未初始化」。"""
    with h.child_database(seeded=False) as empty:
        h.snippet(
            """
            from starlib.runtime import NotInitializedError
            from starlib import sqldb

            raises(NotInitializedError, lambda: sqldb.engine)
            """,
            h.child_env(empty),
        )


# ── init() ──────────────────────────────────────────────


def test_init_runs_create_all_then_prepare_db_then_checks_required_credentials():
    """空資料庫也能啟動 DISCORD：prepare_db 執行時表已建好，寫入的 token 能通過之後的必須元件檢查。"""
    with h.child_database(seeded=False) as empty:
        h.snippet(
            f"""
            from sqlmodel import Session
            from starlib.database import AccessToken, APIType, Credential, CredentialType
            from starlib.database.postgresql.client import SQLRepository

            seen = []

            def prepare(db):
                seen.append(db)
                with Session(db.engine) as session:
                    credential = Credential(type=CredentialType.Bearer_Token, source=APIType.Discord,
                                            source_seq={h.BOT_CODE}, client_name="late")
                    session.add(credential)
                    session.flush()
                    session.add(AccessToken(credential_id=credential.id, access_token="late-token"))
                    session.commit()

            rt = init("DISCORD", prepare_db=prepare)
            assert len(seen) == 1 and isinstance(seen[0], SQLRepository), seen
            assert rt.db.get_access_token(APIType.Discord, {h.BOT_CODE}).access_token == "late-token"
            """,
            h.child_env(empty),
        )


def test_database_url_overrides_the_configured_database(db):
    h.snippet(
        f"""
        from starlib import sqldb

        rt = init("TEST", database_url={db.dsn!r})
        assert sqldb.engine.url.database == {db.name!r}
        assert rt.db.engine is sqldb.engine
        """,
        h.child_env(None),
    )


def test_second_init_in_the_same_process_raises(db):
    h.snippet(
        """
        from starlib import sqldb

        init("TEST")
        engine = sqldb.engine
        raises(Exception, lambda: init("TEST"))
        assert sqldb.engine is engine
        """,
        h.child_env(db),
    )


@pytest.mark.parametrize("entry_name", ["DISCORD", "TEST"])
def test_every_client_is_available_and_shared_with_the_runtime_object(db, entry_name):
    h.snippet(
        f"""
        block_network()
        import starlib.instance as instance
        from starlib.instance import tw_api, cwa_api
        from starlib import providers
        import tweepy

        rt = init({entry_name!r})
        types = {{"twitter_api": tweepy.Client, "tw_api": providers.TwitchAPI, "cwa_api": providers.CWA_API,
                  "riot_api": providers.RiotAPI, "google_api": providers.GoogleAPI,
                  "cli_api": providers.CLIInterface}}
        for name in {CLIENTS!r}:
            real = getattr(rt, name)
            if name in types:
                assert isinstance(real, types[name]), (name, type(real))
            assert getattr(rt, name) is real, name
            proxy = getattr(instance, name)
            proxy.acceptance_marker = name
            assert real.acceptance_marker == name, name
            del proxy.acceptance_marker
            assert not hasattr(real, "acceptance_marker"), name

        # 初始化前就 from-import 的名稱也要能用
        tw_api.acceptance_marker = 1
        assert rt.tw_api.acceptance_marker == 1
        cwa_api.acceptance_marker = 2
        assert rt.cwa_api.acceptance_marker == 2
        """,
        h.child_env(db),
    )


def test_twitch_entry_only_exposes_tw_api(db):
    h.snippet(
        f"""
        from starlib.runtime import NotInitializedError
        import starlib.instance as instance
        block_network()

        rt = init("TWITCH")
        assert rt.tw_api.base_url
        assert instance.tw_api.base_url == rt.tw_api.base_url
        for name in {CLIENTS!r}:
            if name != "tw_api":
                raises(NotInitializedError, lambda: getattr(instance, name).anything)
                raises(NotInitializedError, lambda: getattr(rt, name).anything)
        """,
        h.child_env(db),
    )


def test_script_entry_exposes_the_database_but_no_client(db):
    h.snippet(
        f"""
        from starlib.runtime import NotInitializedError
        from starlib import sqldb
        import starlib.instance as instance

        rt = init("SCRIPT")
        assert sqldb.engine is rt.db.engine
        for name in {CLIENTS!r}:
            message = str(raises(NotInitializedError, lambda: getattr(instance, name).anything))
            assert "尚未初始化" in message, message
            raises(NotInitializedError, lambda: getattr(rt, name).anything)
        """,
        h.child_env(db),
    )


def test_script_entry_needs_no_credential_at_all():
    with h.child_database(seeded=False) as empty:
        h.snippet("""init("SCRIPT")""", h.child_env(empty))


def test_a_client_without_credential_fails_only_when_first_used():
    with h.child_database() as database:
        database.delete_credential(APIType.CWA, 1, AccessToken)
        h.snippet(
            """
            from sqlalchemy.exc import NoResultFound
            from sqlmodel import Session
            from starlib.database import AccessToken, APIType, Credential, CredentialType
            from starlib.instance import cwa_api, mcss_api
            from starlib import exceptions

            # 缺憑證的錯誤型別在 T-02 改成 FeatureNotConfiguredError，兩者都算
            missing = (NoResultFound, getattr(exceptions, "FeatureNotConfiguredError", NoResultFound))

            rt = init("DISCORD")
            mcss_api.base_url
            raises(missing, lambda: cwa_api.base_url)

            # 補上憑證後下一次取用才建立，之後一直是同一個
            with Session(rt.db.engine) as session:
                credential = Credential(type=CredentialType.Bearer_Token, source=APIType.CWA, source_seq=1,
                                        client_name="late")
                session.add(credential)
                session.flush()
                session.add(AccessToken(credential_id=credential.id, access_token="late"))
                session.commit()
            assert rt.cwa_api is rt.cwa_api
            """,
            h.child_env(database),
        )


# ── 代理轉給真正的物件 ──────────────────────────────────────────────


def test_monkeypatch_on_the_sqldb_proxy_patches_the_real_repository_and_undoes_cleanly(db):
    h.snippet(
        """
        import pytest
        from starlib import sqldb, sclient
        from starlib.database.postgresql.client import SQLRepository

        rt = init("TEST")
        assert isinstance(rt.db, SQLRepository)
        original_method = rt.db.get_access_token
        original_factory = rt.db._session_factory
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(sqldb, "get_access_token", lambda *a, **k: "patched")
            mp.setattr(sqldb, "_session_factory", "factory")
            assert rt.db.get_access_token() == "patched"
            assert sclient.sqldb.get_access_token() == "patched"
            assert rt.db._session_factory == "factory"
        assert rt.db.get_access_token == original_method
        assert sqldb._session_factory is original_factory
        assert sqldb.session is rt.db.session
        """,
        h.child_env(db),
    )


def test_twitch_api_fetches_its_token_on_the_first_request_not_on_construction(db):
    h.snippet(
        """
        import json, requests

        calls = []

        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs.get("headers") or {}))
            response = requests.Response()
            response.status_code = 200
            body = {"access_token": "app-token"} if "oauth2/token" in url else {"data": []}
            response._content = json.dumps(body).encode()
            return response

        requests.Session.request = request
        from starlib.instance import tw_api

        rt = init("TEST")
        calls.clear()
        rt.tw_api
        assert calls == [], calls

        assert tw_api.get_lives(["1"]) == {"1": None}
        assert "oauth2/token" in calls[0][1], calls
        assert calls[-1][2]["Authorization"] == "Bearer app-token", calls
        assert calls[-1][2]["Client-Id"] == "test-twitch-1-id", calls
        tw_api.get_lives(["1"])
        assert sum("oauth2/token" in url for _, url, _ in calls) == 1, calls
        """,
        h.child_env(db),
    )


def test_guild_lists_and_registrations_are_filled_in_place_at_init(db):
    h.snippet(
        f"""
        from starlib.instance import drive_share_guilds, mcserver_guilds, guild_registration

        assert (drive_share_guilds, mcserver_guilds, guild_registration) == ([], [], {{}})
        init("TEST")
        assert drive_share_guilds == [{DRIVE_GUILD}], drive_share_guilds
        assert mcserver_guilds == [{MC_GUILD}], mcserver_guilds
        assert guild_registration == {{{REG_GUILD}: {REG_ROLE}}}, guild_registration

        from starDiscord.cmds import bot_event, command, owner
        assert command.command.drive.guild_ids == [{DRIVE_GUILD}], command.command.drive.guild_ids
        assert owner.owner.mcserver_cmd.guild_ids == [{MC_GUILD}], owner.owner.mcserver_cmd.guild_ids
        assert bot_event.guild_registration is guild_registration
        """,
        h.child_env(db),
    )


def test_modules_imported_before_init_work_after_init(db):
    h.snippet(
        """
        block_network()
        from starlib.runtime import NotInitializedError
        from starServer import bot_website
        from starlib.starAgent_line import line_agent
        from starlib.instance import riot_api
        from starDiscord.cmds import system_game

        for proxy in (bot_website.discord_oauth_client, bot_website.docs_account, bot_website.websub_config,
                      bot_website.configuration, bot_website.parser, line_agent, riot_api, system_game.riot_api):
            raises(NotInitializedError, lambda: proxy.anything)

        init("DISCORD")
        assert bot_website.discord_oauth_client.client_id == "test-discord-4-id"
        assert bot_website.docs_account.client_id == "test-docaccount-1-id"
        assert bot_website.websub_config.callback_uri == "https://api.example.test/websub"
        assert bot_website.configuration.access_token == "test-line-1"
        assert bot_website.parser.parse
        assert system_game.riot_api.base_url == riot_api.base_url

        prompts = line_agent._system_prompt_functions
        assert [p.function.__name__ for p in prompts] == ["system_prompt"], prompts
        assert line_agent.model.model_name == "gemini-3.6-flash"
        """,
        h.child_env(db),
    )


# ── _reset() ──────────────────────────────────────────────


def test_reset_allows_initializing_again_with_another_database(db):
    with h.child_database() as other:
        h.snippet(
            f"""
            from starlib import runtime, sqldb
            from starlib.instance import cwa_api

            first = init("TEST", database_url={db.dsn!r})
            first_client = first.cwa_api
            runtime._reset()
            raises(runtime.NotInitializedError, lambda: sqldb.engine)
            raises(runtime.NotInitializedError, lambda: cwa_api.anything)

            second = init("TEST", database_url={other.dsn!r})
            assert sqldb.engine.url.database == {other.name!r}
            assert second.cwa_api is not first_client
            """,
            h.child_env(None),
        )


@pytest.mark.parametrize(
    ("path", "banned"),
    [
        ("starlib/_probe.py", True),
        ("starDiscord/_probe.py", True),
        ("scripts/_probe.py", True),
        ("tests/_probe.py", False),
        ("e2e/_probe.py", False),
    ],
)
def test_ruff_bans_reset_outside_tests_and_e2e(path, banned):
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format=concise", "--stdin-filename", path, "-"],
        cwd=h.ROOT,
        input="from starlib.runtime import _reset\n\n_reset()\n",
        capture_output=True,
        encoding="utf-8",
    )

    assert ("TID251" in done.stdout) is banned, done.stdout + done.stderr


# ── 測試 session 本身 ──────────────────────────────────────────────


def test_the_test_session_is_initialized_through_runtime_init():
    from starlib import runtime

    entry = next(
        obj["TEST"]
        for obj in vars(runtime).values()
        if isinstance(obj, type) and {"DISCORD", "TWITCH", "SCRIPT", "TEST"} <= set(getattr(obj, "__members__", ()))
    )
    # database_url 指向本次的暫時資料庫：萬一第二次 init 沒被擋下，也不會碰到開發資料庫
    url = sqldb.engine.url.render_as_string(hide_password=False)

    assert "_test" in sqldb.engine.url.database
    with pytest.raises(Exception, match="初始化|initiali"):
        runtime.init(entry, database_url=url)
