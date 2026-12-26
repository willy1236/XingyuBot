"""AI 對話路徑的錯誤回報：Sentry 事件與本機 log 不帶出稱呼、梗、事實記憶與 prompt 原文。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
import sentry_sdk
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from pydantic_ai.models.function import FunctionModel
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.utils import event_from_exception

import bootstrap
import sentry_bootstrap
from starDiscord.ai_chat import pipeline
from starlib.ai_chat import memory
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


def chained_failure() -> BaseException:
    """在 AI 模組的堆疊裡丟出、訊息與例外鏈都帶原文的例外。"""
    code = "def boom():\n    try:\n        raise KeyError(secret)\n    except KeyError:\n        raise RuntimeError(secret)\n"
    scope = {"__name__": "starlib.ai_chat.fake", "secret": ECHO}
    exec(code, scope)  # noqa: S102
    try:
        scope["boom"]()
    except RuntimeError as exc:
        return exc
    raise AssertionError("沒有丟出例外")


def test_given_a_chained_ai_exception_when_reported_then_no_value_in_the_chain_is_sent():
    event, hint = event_from_exception(chained_failure())

    sent = sentry_bootstrap.before_send(event, hint)

    assert len(sent["exception"]["values"]) == 2
    assert_clean([sent])


def test_given_an_ai_exception_when_logged_locally_then_only_locations_and_types_remain():
    exc = chained_failure()

    rendered = bootstrap.format_exc_info(None, "warning", {"event": "x", "exc_info": exc})["exception"]

    assert "KeyError" in rendered and "RuntimeError" in rendered and "boom" in rendered
    assert ECHO not in rendered


def test_given_an_unrelated_exception_then_it_is_reported_and_logged_in_full():
    def boom():
        local_value = "一般的區域變數"
        raise RuntimeError(local_value)

    try:
        boom()
    except RuntimeError as exc:
        event, hint = event_from_exception(exc, client_options=sentry_sdk.consts.DEFAULT_OPTIONS)
        rendered = bootstrap.format_exc_info(None, "warning", {"event": "x", "exc_info": exc})["exception"]

    sent = sentry_bootstrap.before_send(event, hint)

    assert "一般的區域變數" in json.dumps(sent, default=repr, ensure_ascii=False)
    assert "一般的區域變數" in rendered
