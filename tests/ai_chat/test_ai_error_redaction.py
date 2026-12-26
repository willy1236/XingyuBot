"""AI 對話路徑的錯誤回報：Sentry 事件與本機 log 不帶出稱呼、梗、事實記憶與 prompt 原文。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import sentry_sdk
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from pydantic_ai.models.function import FunctionModel
from sentry_sdk.transport import Transport
from sqlalchemy.exc import SQLAlchemyError

import bootstrap
import sentry_bootstrap
import starServer.dashboard
from starDiscord.ai_chat import pipeline
from starDiscord.ai_chat.proposal import ProposalView
from starDiscord.bot import DiscordBot
from starDiscord.cmds.ai_chat import AIChat
from starDiscord.cmds.error import error as ErrorCog
from starDiscord.cmds.memory import Memory, _memory_autocomplete
from starlib import sqldb
from starlib.ai_chat import access, memory, safety_events
from starlib.ai_chat import persona as ai_persona
from starlib.ai_chat.safety_events import BlockedEvent
from starServer.dashboard.db import run_db
from tests.ai_chat.fakes import next_guild_id, next_id, remember
from tests.ai_chat.test_memory import handle, persona_file, scene, trigger, user  # noqa: F401  (fixtures)
from tests.ai_chat.test_memory_cmd import make_ctx

pytestmark = pytest.mark.usefixtures("real_memory")

# Sentry 事件附原始碼行，所以假資料用拼接寫：事件裡出現完整字串就一定是執行期資料
ADDRESS = "機密" + "稱呼"
JOKE = "機密" + "的梗"
FACT = "我住在" + "機密市"
SAID = "機密的" + "這句話"
ECHO = "機密的" + "供應商回顯"
SECRETS = (ADDRESS, JOKE, FACT, SAID, ECHO)


class Collect(Transport):
    def __init__(self, sent: list[dict]):
        super().__init__()
        self.sent = sent

    def capture_envelope(self, envelope) -> None:
        if (event := envelope.get_event()) is not None:
            self.sent.append(event)


@pytest.fixture
def events():
    """照正式環境的初始化設定處理過、原本會送出的事件；只換掉傳送端。"""
    sent: list[dict] = []
    client = sentry_sdk.Client(
        dsn="https://public@sentry.invalid/1", transport=Collect(sent), **sentry_bootstrap.sentry_options()
    )
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.clear_breadcrumbs()
        yield sent


@pytest.fixture
def output():
    """照正式環境格式化的本機 log。"""
    text = io.StringIO()
    handler = logging.StreamHandler(text)
    handler.setFormatter(bootstrap.log_formatter())
    logging.getLogger().addHandler(handler)
    yield text
    logging.getLogger().removeHandler(handler)


def assert_clean(sent: list[dict], *outputs: str, ids: tuple[int, ...] = ()) -> None:
    assert sent
    dumped = [json.dumps(sent, default=repr, ensure_ascii=False), *outputs]
    forbidden = [*SECRETS, *map(str, ids)]
    assert not [s for s in forbidden for d in dumped if s in d]


def unavailable(*args, **kwargs):
    raise ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m", body={"error": ECHO})


def store(user: int, guild: int) -> None:
    remember(user, guild, facts=[FACT], address=ADDRESS, add_jokes=[JOKE])


def test_given_extraction_keeps_failing_when_reported_then_no_member_text_or_id_gets_out(
    monkeypatch, real_memory, events, output
):
    user, guild = next_id(), next_guild_id()
    real_memory.append(user)
    store(user, guild)
    events.clear()
    monkeypatch.setattr(memory, "RETRY_DELAY_SECONDS", 0)

    with memory.extract_agent.override(model=FunctionModel(unavailable)):
        asyncio.run(pipeline._extract(user, guild, SAID, None, datetime.now(UTC), set()))

    assert_clean(events, output.getvalue(), ids=(user, guild))


def test_given_the_reply_model_fails_when_reported_then_the_event_has_no_prompt_text(
    monkeypatch,
    bot,
    scene,
    persona_file,
    real_memory,
    events,  # noqa: F811
):
    from starDiscord.ai_chat import agent

    user, guild = scene.member.id, scene.guild.id
    real_memory.append(user)
    store(user, guild)
    events.clear()
    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)
    msg, _ = trigger(bot, scene, SAID)

    with (
        agent.reply_agent.override(model=FunctionModel(unavailable)),
        memory.extract_agent.override(model=FunctionModel(unavailable)),
    ):
        monkeypatch.setattr(memory, "RETRY_DELAY_SECONDS", 0)
        handle(bot, msg)

    assert_clean(events)


def test_given_a_db_write_fails_when_reported_then_neither_events_nor_local_output_have_the_text(events, output):
    """第一筆事件來自共用 DB 層，早於呼叫端；之後呼叫端在情境外記同一個例外鏈。"""
    # bigint 溢位讓寫入在 DB 失敗，SQLAlchemy 的例外訊息附上整組參數
    blocked = BlockedEvent(
        guild_id=2**64, channel_id=1, user_id=1, kind="reply", trigger_message_id=1, context=SAID, detail=ECHO
    )
    try:
        with pytest.raises(SQLAlchemyError):
            safety_events.record(blocked)
        assert_clean(events)

        try:
            with sentry_bootstrap.ai_context():
                try:
                    safety_events.record(blocked)
                except SQLAlchemyError as exc:
                    raise RuntimeError(ECHO) from exc
        except RuntimeError:
            logging.getLogger("uvicorn_like_caller").exception("寫入失敗")
    finally:
        sqldb.release_session()

    assert_clean(events, output.getvalue())
    assert "DataError" in output.getvalue() and "RuntimeError" in output.getvalue()


def test_given_an_ai_command_fails_when_the_error_listener_handles_it_then_every_outlet_gets_only_types_and_places(
    monkeypatch, bot, events, output
):
    user, guild = next_id(), next_guild_id()

    def fail(*args):
        raise SQLAlchemyError(SAID)

    monkeypatch.setattr(ai_persona, "set_supplement", fail)
    monkeypatch.setattr(access, "guild_enabled", lambda guild_id: True)
    ctx = make_ctx(bot, user, guild_id=guild)
    ctx.command, ctx.selected_options, ctx.channel = "ai persona set", [SAID], SimpleNamespace(id=next_id())
    ctx.author.guild_permissions = SimpleNamespace(manage_guild=True)
    ctx.author.display_avatar = SimpleNamespace(url="")
    report = AsyncMock()
    reporter = SimpleNamespace(_report_channel=lambda *args: SimpleNamespace(send=report))
    errors = ErrorCog(SimpleNamespace(error=partial(DiscordBot.error, reporter)))
    [set_command] = [c for c in commands_of(AIChat) if c.name == "set"]

    async def go():
        try:
            await set_command.callback(AIChat(bot), ctx, SAID)
        except SQLAlchemyError as exc:
            await errors.on_application_command_error(ctx, discord.ApplicationCommandInvokeError(exc))
        logging.getLogger("unrelated").error("下一筆無關的事件")

    asyncio.run(go())

    embed = json.dumps(report.await_args.kwargs["embed"].to_dict(), ensure_ascii=False)
    assert "SQLAlchemyError" in embed
    assert events[-1]["logentry"]["message"] == "下一筆無關的事件"
    assert_clean(events, output.getvalue(), embed, str(ctx.respond.await_args_list), ids=(user, guild))

    # 自動完成：選項正常產生，py-cord 在 callback 回傳後送出時才失敗
    monkeypatch.setattr(memory, "styles_of", lambda user_id: [])
    monkeypatch.setattr(memory, "list_for", lambda user_id: [SimpleNamespace(content=SAID, id=1)])
    events.clear()
    send = AsyncMock(side_effect=RuntimeError(ECHO))
    focused = {"name": "memory", "value": "", "focused": True}
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=user),
        data={"options": [{"name": "delete", "type": 1, "options": [focused]}]},
        response=SimpleNamespace(send_autocomplete_result=send),
    )

    async def autocomplete() -> None:
        async def wait_for(*args, **kwargs):
            await asyncio.sleep(0.5)
            raise TimeoutError

        fake = MagicMock(spec=DiscordBot)
        fake._bot = SimpleNamespace(loop=asyncio.get_running_loop(), wait_for=wait_for)
        fake.get_autocomplete_context = AsyncMock(return_value=SimpleNamespace(interaction=interaction, bot=bot))
        [group] = Memory(bot).__cog_commands__
        await DiscordBot.on_application_command_auto_complete(fake, interaction, group)

    asyncio.run(autocomplete())

    assert [c.value for c in send.await_args.kwargs["choices"]] == ["1"]
    assert "RuntimeError" in output.getvalue()
    assert_clean(events, output.getvalue(), ids=(user, guild))


def test_given_a_dashboard_ai_route_when_access_logged_then_only_the_route_template_and_status_remain(
    monkeypatch, events
):
    """存取紀錄由 uvicorn 自己的 logger 寫，E2E 不看它。"""
    importlib.import_module("starServer.bot_website")
    bootstrap.install_log_filters()
    access_log = logging.getLogger("uvicorn.access")
    lines = io.StringIO()
    handler = logging.StreamHandler(lines)
    monkeypatch.setattr(access_log, "handlers", [handler])
    monkeypatch.setattr(access_log, "level", logging.INFO)
    access_log.manager._clear_cache()
    user = next_id()

    path = f"/dashboard/ops/ai/memories/{user}/style/s%3A1%3Aaddress?guild_id=1"
    access_log.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "DELETE", path, "1.1", 204)
    # 登入頁的 query 帶著後台網址，本身不是 AI 路由
    login = "/to/dashboard-login?next=/dashboard/ops/ai/memories"
    access_log.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "GET", login, "1.1", 200)
    logging.getLogger("unrelated").error("下一筆無關的事件")

    assert lines.getvalue().splitlines() == [
        '- - "DELETE /dashboard/ops/ai/memories/{user_id}/style/{ref} HTTP/1.1" 204',
        f'127.0.0.1:5 - "GET {login} HTTP/1.1" 200',
    ]
    assert sentry_bootstrap.before_send_transaction({"request": {"url": f"https://x.invalid{login}"}}, {})
    assert_clean(events, ids=(user,))


def commands_of(cog: type) -> list:
    pending, leaves = list(cog.__cog_commands__), []
    while pending:
        command = pending.pop()
        children = getattr(command, "subcommands", None)
        if children is None:
            leaves.append(command)
        else:
            pending.extend(children)
    return leaves


def test_given_the_ai_entries_without_a_model_call_then_each_marks_the_context():
    """會呼叫模型的入口漏標時模型工廠直接報錯；指令、按鈕與後台 API 不呼叫模型，靠這裡檢查。"""
    commands = [*commands_of(Memory), *commands_of(AIChat)]
    callbacks = [c.callback for c in commands]
    callbacks += [_memory_autocomplete, ProposalView.confirm, ProposalView.cancel]
    assert len(commands) >= 8
    assert not [f.__qualname__ for f in callbacks if not getattr(f, "__ai_entry__", False)]

    routers = [
        importlib.import_module(f"starServer.dashboard.{path.stem}").router
        for path in Path(starServer.dashboard.__path__[0]).glob("ops_ai*.py")
    ]
    assert routers
    assert all(sentry_bootstrap.ai_request in [d.dependency for d in r.dependencies] for r in routers)

    async def in_dashboard_executor() -> None:
        with sentry_bootstrap.ai_context():
            await run_db(sentry_bootstrap.require_ai_context)

    asyncio.run(in_dashboard_executor())
