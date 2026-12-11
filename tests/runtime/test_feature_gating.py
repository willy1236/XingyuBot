"""T-02 驗收：缺少非必須憑證時，只有需要它的功能回覆「此功能未設定」，bot 照常上線。

測在 `starlib.runtime.is_configured`、`FeatureNotConfiguredError`、憑證讀取方法與 provider 的公開行為，
以及 Discord 端把這個錯誤轉成使用者回覆的三個出口（指令錯誤處理、view 的 on_error、事件的 on_error）。
需要「啟動」才看得到的 log 與上線，用一個子 process（見最後一條）。

不在這裡：`/lol` 等指令本體的呼叫（要連 Discord）、背景 thread 的盤點、README 對照表、正式機 log（人工驗，見報告）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy import delete, update

from starlib import runtime
from starlib.database import (
    AccessToken,
    APIType,
    Credential,
    CredentialType,
    IdentifierSecret,
    OAuthClient,
    WebSubConfig,
)
from starlib.exceptions import FeatureNotConfiguredError, StarException
from tests.runtime import harness as h
from tests.runtime.feature_env import Blank, Missing

NOT_CONFIGURED = "此功能未設定"


def not_configured(call) -> FeatureNotConfiguredError:
    """呼叫 `call`，回傳它拋出的 FeatureNotConfiguredError；沒拋或拋別的錯誤都是失敗，訊息指出實際發生什麼。"""
    try:
        call()
    except FeatureNotConfiguredError as exc:
        return exc
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"拋出 {type(exc).__name__}: {exc}，不是 FeatureNotConfiguredError")
    pytest.fail("缺憑證卻沒有拋出 FeatureNotConfiguredError")


# ── 憑證讀取：整組不存在，或必要欄位是空值，都拋「未設定」 ──────────────────────────
#
# 四個讀取方法各有自己的必要欄位，所以各自一組；指令當場建立的 provider 都經過這四個方法。
READERS = [
    ("get_access_token", APIType.Riot, 1, AccessToken, "access_token"),
    ("get_identifier_secret", APIType.Twitch, 1, IdentifierSecret, "client_secret"),
    ("get_oauth_client", APIType.Discord, 4, OAuthClient, "client_secret"),
    ("get_websub_config", APIType.Google, 4, WebSubConfig, "callback_uri"),
]


@pytest.mark.parametrize("mode", ["missing", "blank"])
@pytest.mark.parametrize(("reader", "source", "seq", "model", "field"), READERS, ids=[r[0] for r in READERS])
def test_reader_raises_not_configured_when_credential_is_missing_or_blank(
    repo, mode, reader, source, seq, model, field
):
    read = getattr(repo, reader)
    read(source, seq)  # 憑證齊全時照常回傳
    credential_id = repo.get_credential(source, seq).id

    if mode == "blank":
        repo.session.exec(update(model).where(model.credential_id == credential_id).values({field: ""}))
    else:
        for table in (AccessToken, IdentifierSecret, OAuthClient, WebSubConfig):
            repo.session.exec(delete(table).where(table.credential_id == credential_id))
        repo.session.exec(delete(Credential).where(Credential.id == credential_id))
    repo.session.flush()
    repo.session.expire_all()

    error = not_configured(lambda: read(source, seq))
    assert isinstance(error, StarException)
    assert error.message == NOT_CONFIGURED
    assert error.original_message is None, "帶 original_message 會被回報給 owner"


# ── 啟動後：is_configured 與 client ──────────────────────────


def test_is_configured_before_init_raises_not_initialized(uninitialized):
    with pytest.raises(runtime.NotInitializedError):
        runtime.is_configured(APIType.Riot)


def test_missing_or_blank_credentials_disable_only_their_own_provider(start):
    from starlib import instance
    from starlib.providers.game.platforms import ApexAPI, NetBirdAPI, OsuAPI, RiotAPI, SteamAPI, ZeroTierAPI

    start(
        Missing(APIType.Riot),
        Missing(APIType.Osu),
        Missing(APIType.ApexStatue),
        Missing(APIType.ZeroTier),
        Missing(APIType.NetBird),
        Blank(APIType.Steam, 1, AccessToken, "access_token"),
    )
    cases = [
        (APIType.Riot, RiotAPI),
        (APIType.Osu, OsuAPI),
        (APIType.ApexStatue, ApexAPI),
        (APIType.ZeroTier, ZeroTierAPI),
        (APIType.NetBird, NetBirdAPI),
        (APIType.Steam, SteamAPI),  # 資料列存在、必要欄位是空值：視同未設定
    ]
    problems = []
    for api_type, provider in cases:
        if runtime.is_configured(api_type):
            problems.append(f"{api_type.name} 缺憑證，is_configured 卻是 True")
        try:
            provider()
        except FeatureNotConfiguredError:
            pass
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{provider.__name__}() 缺憑證時拋出 {type(exc).__name__}，不是 FeatureNotConfiguredError")
        else:
            problems.append(f"{provider.__name__}() 缺憑證卻建立成功")
    not_configured(lambda: instance.riot_api.anything)  # 模組層級的 client 代理
    # 沒被關掉的照常運作：同一個 cog 裡其他服務不受影響
    if not runtime.is_configured(APIType.MCSMANAGER):
        problems.append("MCSMANAGER 憑證齊全，is_configured 卻是 False")
    assert not problems, "\n".join(problems)


def test_a_failed_client_build_is_retried_on_next_use_but_is_configured_stays_as_at_startup(start):
    from starlib import instance

    db = start(Missing(APIType.Riot))
    not_configured(lambda: instance.riot_api.anything)

    db.add_credential(
        APIType.Riot,
        1,
        CredentialType.Bearer_Token,
        lambda cid: AccessToken(credential_id=cid, access_token="late", expires_at=None),
    )

    # 第二次取用重新建構；記住失敗的話這裡會再拋 FeatureNotConfiguredError
    assert instance.riot_api.key == "late"
    assert runtime.is_configured(APIType.Riot) is False, "is_configured 只看初始化時的結果，不重查"


# ── 錯誤轉成使用者看得到的回覆：三個出口 ──────────────────────────


@pytest.fixture
def no_report(monkeypatch, caplog):
    """攔下所有「回報」的出口：Sentry 與 ERROR 以上的 log。"""
    import sentry_sdk

    import sentry_bootstrap

    captured = MagicMock()
    for target in (sentry_bootstrap, "capture_exception_safe"), (sentry_sdk, "capture_exception"):
        monkeypatch.setattr(*target, captured)
    import starDiscord.cmds.error as error_module

    monkeypatch.setattr(error_module, "capture_exception_safe", captured)
    caplog.set_level(logging.ERROR)

    def assert_nothing_reported():
        assert not captured.called, f"不該送 Sentry：{captured.call_args_list}"
        assert not caplog.records, [r.getMessage() for r in caplog.records]

    return assert_nothing_reported


def replies(*mocks: AsyncMock) -> list[tuple[str, bool]]:
    result = []
    for mock in mocks:
        for call in mock.call_args_list:
            text = call.args[0] if call.args else call.kwargs.get("content")
            result.append((text, call.kwargs.get("ephemeral")))
    return result


def test_command_error_replies_ephemeral_not_configured_without_owner_report_or_sentry(no_report):
    from starDiscord.cmds.error import error as ErrorCog

    bot = MagicMock()
    bot.error = AsyncMock()
    ctx = MagicMock()
    ctx.respond = AsyncMock()
    failure = discord.ApplicationCommandInvokeError(FeatureNotConfiguredError(APIType.Riot, 1))

    asyncio.run(ErrorCog(bot).on_application_command_error(ctx, failure))

    assert replies(ctx.respond) == [(NOT_CONFIGURED, True)]
    bot.error.assert_not_called()  # owner 錯誤頻道
    no_report()


def test_button_press_replies_the_operator_ephemeral_not_configured(no_report):
    from starDiscord.uiElement.view import McServerPanel

    interaction = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.followup.send = AsyncMock()
    panel = object.__new__(McServerPanel)

    asyncio.run(panel.on_error(FeatureNotConfiguredError(APIType.MCSMANAGER, 1), MagicMock(), interaction))

    assert replies(interaction.response.send_message, interaction.followup.send) == [(NOT_CONFIGURED, True)]
    no_report()


def test_event_listener_error_is_skipped_silently(no_report, capfd):
    from starDiscord.bot import DiscordBot

    bot = object.__new__(DiscordBot)

    async def run():
        try:
            raise FeatureNotConfiguredError(APIType.Twitch, 1)
        except FeatureNotConfiguredError:
            await bot.on_error("on_member_join")

    asyncio.run(run())

    assert capfd.readouterr().err == "", "靜默略過：連 traceback 都不印"
    no_report()


# ── 啟動 log（要真的啟動 process 才看得到）────────────────────────


def test_startup_logs_one_warning_listing_what_was_disabled_and_the_bot_still_comes_online():
    with h.child_database() as db, h.fake_sentry() as sentry:
        db.delete_credential(APIType.Riot, 1, AccessToken)
        db.delete_credential(APIType.CWA, 1, AccessToken)
        db.delete_credential(APIType.MCSMANAGER, 1, AccessToken)
        # seed 沒有 Steam；補上，才能驗「有設定的憑證不在關閉清單」
        db.add_credential(
            APIType.Steam,
            1,
            CredentialType.Bearer_Token,
            lambda cid: AccessToken(credential_id=cid, access_token="steam-token", expires_at=None),
        )
        run = h.launch("main", h.child_env(db, **sentry.env()), fake="discord-login")

        online = next((line for line in run.output.splitlines() if line.startswith("MARKER discord-login ")), None)
        assert online, f"缺非必須憑證時 bot 沒有上線\n{run.tail()}"
        assert json.loads(online.split(" ", 2)[2])["token"] == h.DISCORD_TOKEN
        line = run.log_line("warning", "Riot", "CWA", "MCSManager", "排程", "AI")
        assert line, f"沒有一行 warning 同時列出缺少的憑證、關閉的排程與 AI 工具\n{run.tail()}"
        assert not sentry.events, f"關閉清單不該送 Sentry：{sentry.texts()}"
        assert not run.log_line("warning", "Steam"), "有設定的憑證不該出現在關閉清單"
