"""AI 對話路徑的錯誤回報：Sentry 事件與本機 log 不帶出稱呼、梗、事實記憶與 prompt 原文。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sentry_sdk
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from pydantic_ai.models.function import FunctionModel
from sentry_sdk.integrations.logging import LoggingIntegration
from sqlalchemy.exc import SQLAlchemyError

import bootstrap
import sentry_bootstrap
import starServer.dashboard
from starDiscord.ai_chat import pipeline
from starDiscord.ai_chat.proposal import ProposalView
from starDiscord.cmds.ai_chat import AIChat
from starDiscord.cmds.memory import Memory, _memory_autocomplete
from starlib import sqldb
from starlib.ai_chat import memory, safety_events
from starlib.ai_chat.safety_events import BlockedEvent
from starServer.dashboard.db import run_db
from tests.ai_chat.fakes import next_guild_id, next_id, remember
from tests.ai_chat.test_memory import handle, persona_file, scene, trigger, user  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("real_memory")

# Sentry 事件附原始碼行，所以假資料用拼接寫：事件裡出現完整字串就一定是執行期資料
ADDRESS = "機密" + "稱呼"
JOKE = "機密" + "的梗"
FACT = "我住在" + "機密市"
SAID = "機密的" + "這句話"
ECHO = "機密的" + "供應商回顯"
SECRETS = (ADDRESS, JOKE, FACT, SAID, ECHO)


@pytest.fixture
def events():
    """照正式環境的 `before_send` 處理過、原本會送出的事件。"""
    sent: list[dict] = []

    def keep(event, hint):
        if (kept := sentry_bootstrap.before_send(event, hint)) is not None:
            sent.append(kept)
        return None

    client = sentry_sdk.Client(
        dsn="https://public@sentry.invalid/1",
        before_send=keep,
        default_integrations=False,
        integrations=[LoggingIntegration()],
    )
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        yield sent


def assert_clean(sent: list[dict]) -> None:
    assert sent
    dumped = json.dumps(sent, default=repr, ensure_ascii=False)
    assert not [s for s in SECRETS if s in dumped]


def unavailable(*args, **kwargs):
    raise ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m", body={"error": ECHO})


def store(user: int, guild: int) -> None:
    remember(user, guild, facts=[FACT], address=ADDRESS, add_jokes=[JOKE])


def test_given_extraction_keeps_failing_when_reported_then_the_event_has_no_member_text(
    monkeypatch, real_memory, events
):
    user, guild = next_id(), next_guild_id()
    real_memory.append(user)
    store(user, guild)
    events.clear()
    monkeypatch.setattr(memory, "RETRY_DELAY_SECONDS", 0)

    with memory.extract_agent.override(model=FunctionModel(unavailable)):
        asyncio.run(pipeline._extract(user, guild, SAID, None, datetime.now(UTC), set()))

    assert_clean(events)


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


def test_given_a_db_write_fails_when_reported_then_neither_events_nor_local_output_have_the_text(events):
    """第一筆事件來自共用 DB 層，早於呼叫端；之後呼叫端在情境外記同一個例外鏈。"""
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(bootstrap.log_formatter())
    logging.getLogger().addHandler(handler)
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
        logging.getLogger().removeHandler(handler)
        sqldb.release_session()

    assert_clean(events)
    assert "DataError" in output.getvalue() and "RuntimeError" in output.getvalue()
    assert not [secret for secret in SECRETS if secret in output.getvalue()]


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
