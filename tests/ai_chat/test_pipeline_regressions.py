"""審查發現的回歸測試：呼叫次數計算、失敗與送出失敗、reaction、編輯、記憶抽取與觸發判斷。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.ai_chat import log, memory, model, notices, quota
from starlib.notify_fields import CHANNEL_SPECS
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    make_channel,
    make_guild,
    make_member,
    make_message,
    patch_seam,
)

KEY_CALLS = text("SELECT coalesce(sum(calls), 0) FROM ai_chat.ai_key_usage_daily WHERE day = :day")


def key_calls() -> int:
    with real_sqldb.engine.connect() as conn:
        return conn.execute(KEY_CALLS, {"day": nowtz().astimezone(quota.PACIFIC).date()}).scalar_one()


@pytest.fixture
def scene(bot, enable_ai):
    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    return guild, channel, make_member(guild)


@pytest.fixture
def usage(real_quota, scene):
    """真的 quota 與真的測試資料庫；結束時把整把 key 的呼叫數還原。"""
    guild = scene[0]
    day = nowtz().astimezone(quota.PACIFIC).date()
    with real_sqldb.engine.begin() as conn:
        before = conn.execute(KEY_CALLS, {"day": day}).scalar_one()
    quota.load()
    yield lambda: key_calls() - before
    with real_sqldb.engine.begin() as conn:
        conn.execute(text("DELETE FROM ai_chat.ai_usage_daily WHERE guild_id = :g"), {"g": guild.id})
        conn.execute(text("UPDATE ai_chat.ai_key_usage_daily SET calls = :c WHERE day = :d"), {"c": before, "d": day})
    quota.load()
    real_sqldb.release_session()


@pytest.fixture
def exchanges(monkeypatch):
    recorded = []
    patch_seam(monkeypatch, log, "record_exchange", recorded.append)
    return recorded


def run(bot, message, fn):
    """以 `fn` 當模型跑一次管線，並等背景 task 結束。"""
    from starDiscord.ai_chat.agent import reply_agent
    from starDiscord.ai_chat.pipeline import drain_background, handle_message

    async def go():
        handled = await handle_message(bot, message)
        await drain_background()
        return handled

    with reply_agent.override(model=FunctionModel(fn)):
        return asyncio.run(go())


def mention(bot, channel, member, content="你好"):
    return make_message(channel, member, f"{bot.user.mention} {content}", mentions=[bot.user])


def say(_messages, _info):
    return ModelResponse(parts=[TextPart("好喔")])


def http_error(_messages, _info):
    raise ModelHTTPError(429, "gemini", {"error": {"status": "RESOURCE_EXHAUSTED"}})


def safety_block(_messages, _info):
    return ModelResponse(parts=[], finish_reason="content_filter", provider_details={"finish_reason": "SAFETY"})


def lookup_forever(calls):
    def fn(_messages, _info):
        calls.append(1)
        return ModelResponse(parts=[ToolCallPart("lookup_member_memory", {"user_id": "1"})])

    return fn


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")


# ── 呼叫次數 ──────────────────────────────────────────────


def test_every_model_request_of_a_run_counts_against_the_key(bot, scene, usage):
    _, channel, member = scene
    calls = []

    def two_tools_then_text(messages, info):
        calls.append(1)
        if len(calls) < 3:
            return ModelResponse(parts=[ToolCallPart("lookup_member_memory", {"user_id": "1"})])
        return say(messages, info)

    run(bot, mention(bot, channel, member), two_tools_then_text)

    assert usage() == 3


def test_recall_my_memories_request_counts_against_the_key(bot, scene, usage):
    _, channel, member = scene
    seen = []

    def recall_then_text(messages, info):
        seen.append(messages)
        if len(seen) == 1:
            return ModelResponse(parts=[ToolCallPart("recall_my_memories", {})])
        return say(messages, info)

    msg = mention(bot, channel, member, "我喜歡玩什麼")
    run(bot, msg, recall_then_text)

    assert seen[1][-1].parts[0].tool_name == "recall_my_memories"
    msg.reply.assert_awaited_once()
    assert usage() == 2


@pytest.mark.parametrize("fail", [http_error, safety_block], ids=["api_error", "safety"])
def test_failed_request_counts_against_the_key(bot, scene, usage, monkeypatch, fail):
    from starDiscord.ai_chat import safety

    patch_seam(monkeypatch, safety, "report_blocked", AsyncMock())
    _, channel, member = scene
    msg = mention(bot, channel, member)

    run(bot, msg, fail)

    msg.add_reaction.assert_awaited_once_with("❌")
    assert usage() == 1


def test_endless_tool_calls_are_cut_off(bot, scene, usage):
    _, channel, member = scene
    msg = mention(bot, channel, member)
    calls = []

    run(bot, msg, lookup_forever(calls))

    assert len(calls) == 5
    assert usage() == 5
    msg.add_reaction.assert_awaited_once_with("❌")


def one_proposal_per_request(channel_id, count):
    """每次請求只提一項通知頻道變更，提完 `count` 項才回文字。"""
    types = [spec.key for spec in CHANNEL_SPECS[:count]]
    sent = []

    def fn(messages, info):
        if len(sent) < count:
            sent.append(1)
            args = {"notify_type": types[len(sent) - 1], "channel_id": str(channel_id)}
            return ModelResponse(parts=[ToolCallPart("propose_channel_notify", args)])
        return say(messages, info)

    return fn


@pytest.mark.parametrize("error", ["send", "blank"])
def test_send_failure_still_counts_records_and_reacts(bot, scene, usage, exchanges, error):
    _, channel, member = scene
    msg = mention(bot, channel, member)
    output = "   " if error == "blank" else "好喔"

    def reject(content, **kwargs):
        # blank：Discord 只拒收空白內容
        if error == "send" or not content.strip():
            raise discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "Invalid Form Body")

    msg.reply = AsyncMock(side_effect=reject)

    assert run(bot, msg, lambda m, i: ModelResponse(parts=[TextPart(output)])) is Handling.RESPONDED

    assert usage() == 1
    assert [e.outcome for e in exchanges] == ["error"]
    msg.add_reaction.assert_awaited_once_with("❌")


def test_usage_record_failure_keeps_exchange_record(bot, scene, exchanges, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    patch_seam(monkeypatch, quota, "record", boom)
    _, channel, member = scene

    run(bot, mention(bot, channel, member), say)

    assert [e.outcome for e in exchanges] == ["replied"]


# ── reaction 與編輯 ───────────────────────────────────────


def test_safety_block_is_reported_when_reaction_fails(bot, scene, exchanges, monkeypatch):
    from starDiscord.ai_chat import safety

    report = AsyncMock()
    patch_seam(monkeypatch, safety, "report_blocked", report)
    _, channel, member = scene
    msg = mention(bot, channel, member)
    msg.add_reaction.side_effect = forbidden()

    assert run(bot, msg, safety_block) is Handling.SILENT

    report.assert_awaited_once()
    assert [e.outcome for e in exchanges] == ["safety_blocked"]


def test_limited_is_recorded_when_reaction_fails(bot, scene, exchanges, monkeypatch):
    patch_seam(monkeypatch, quota, "check", lambda guild_id, user_id: "limited")
    _, channel, member = scene
    msg = mention(bot, channel, member)
    msg.add_reaction.side_effect = forbidden()

    assert run(bot, msg, say) is Handling.SILENT

    assert [e.outcome for e in exchanges] == ["limited"]


def test_memory_hint_edit_never_pings(bot, scene, monkeypatch):
    async def remembered(*args):
        return True

    patch_seam(monkeypatch, memory, "extract", remembered)
    patch_seam(monkeypatch, notices, "take_notices", lambda uid, kinds: ["記住了"] if "memory_hint" in kinds else [])
    _, channel, member = scene
    msg = mention(bot, channel, member, "我喜歡拉麵")
    sent = []
    reply = msg.reply.side_effect
    msg.reply.side_effect = lambda *a, **k: sent.append(reply(*a, **k)) or sent[-1]

    run(bot, msg, say)

    allowed = sent[0].edit.await_args.kwargs.get("allowed_mentions")
    assert allowed is not None
    assert allowed.to_dict() == discord.AllowedMentions.none().to_dict()


# ── 模型呼叫前的失敗與權限 ───────────────────────────────


@pytest.mark.parametrize("broken", ["history", "model"])
def test_failure_before_the_run_gets_x_and_record(bot, scene, exchanges, monkeypatch, broken):
    def boom(*args, **kwargs):
        raise forbidden()

    _, channel, member = scene
    msg = mention(bot, channel, member)
    if broken == "history":
        channel.history = boom
    else:
        patch_seam(monkeypatch, model, "chat_model", boom)

    assert run(bot, msg, say) is Handling.RESPONDED

    msg.add_reaction.assert_awaited_once_with("❌")
    assert [e.outcome for e in exchanges] == ["error"]


def test_no_read_message_history_stays_silent(bot, scene):
    _, channel, member = scene
    channel.permissions_for.return_value.read_message_history = False
    msg = mention(bot, channel, member)
    calls = []

    assert run(bot, msg, lambda m, i: calls.append(1) or say(m, i)) is Handling.SILENT

    assert calls == []
    msg.reply.assert_not_awaited()
    msg.add_reaction.assert_not_awaited()


def test_safety_block_cancels_memory_extraction(bot, scene, monkeypatch):
    from starDiscord.ai_chat import safety

    finished = []

    async def slow_extract(*args):
        await asyncio.sleep(0.5)
        finished.append(1)
        return False

    patch_seam(monkeypatch, memory, "extract", slow_extract)
    patch_seam(monkeypatch, safety, "report_blocked", AsyncMock())
    _, channel, member = scene

    run(bot, mention(bot, channel, member, "危險的話"), safety_block)

    assert finished == []


def test_chat_model_requests_time_out_but_memory_model_does_not(monkeypatch):
    monkeypatch.setattr(model, "_models", {})
    monkeypatch.setattr(model.sqldb, "get_access_token", lambda *a: SimpleNamespace(access_token="k"))

    assert (model.chat_model().settings or {}).get("timeout") == 30
    assert "timeout" not in (model.memory_model().settings or {})
    assert "timeout" not in model.model_settings()


# ── 觸發判斷 ──────────────────────────────────────────────


def test_unopened_guild_does_not_fetch_parent_even_when_mentioned(bot):
    guild = make_guild(bot)
    channel = make_channel(guild)
    member = make_member(guild)
    ours = make_message(channel, bot.user, "我是星羽")
    msg = make_message(channel, member, f"{bot.user.mention} 嗨", mentions=[bot.user], reply_to=ours, resolved=False)

    assert run(bot, msg, say) is Handling.NOT_MINE

    channel.fetch_message.assert_not_awaited()


def test_forwarded_bot_message_is_not_a_reply_to_bot(bot, scene):
    _, channel, member = scene
    ours = make_message(channel, bot.user, "我是星羽")
    msg = make_message(channel, member, "", reply_to=ours, resolved=False)
    msg.reference.type = discord.MessageReferenceType.forward

    assert run(bot, msg, say) is Handling.NOT_MINE

    msg.reply.assert_not_awaited()


def test_parent_is_fetched_once(bot, scene):
    _, channel, member = scene
    ours = make_message(channel, bot.user, "我是星羽")
    msg = make_message(channel, member, "嗨", reply_to=ours, resolved=False)

    run(bot, msg, say)

    msg.reply.assert_awaited_once()
    channel.fetch_message.assert_awaited_once_with(ours.id)


def test_meatball_timeout_does_not_wait_for_the_ai_reply(bot, enable_ai, monkeypatch):
    from starDiscord.cmds import bot_event

    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    member = make_member(guild)
    monkeypatch.setattr(bot_event, "happycamp_guild", [guild.id])
    msg = make_message(channel, member, f"{bot.user.mention} 貢丸好吃嗎", mentions=[bot.user])
    timed_out_when_model_ran = []

    def fn(messages, info):
        timed_out_when_model_ran.append(member.timeout_for.await_count)
        return say(messages, info)

    from starDiscord.ai_chat.agent import reply_agent

    with reply_agent.override(model=FunctionModel(fn)):
        asyncio.run(bot_event.event(bot).on_message(msg))

    assert timed_out_when_model_ran == [1]


def test_hitting_the_request_limit_still_posts_the_collected_proposal(bot, scene, usage, exchanges, monkeypatch):
    from starDiscord.ai_chat import pipeline
    from starDiscord.ai_chat.proposal import ProposalView

    posted = []

    async def post(self, send, channel_id):
        posted.append(len(self.items))
        return await send()

    monkeypatch.setattr(ProposalView, "post", post)
    _, channel, member = scene
    member.guild_permissions = discord.Permissions(manage_channels=True)
    msg = mention(bot, channel, member, "把這些通知都改到 #公告")

    run(bot, msg, one_proposal_per_request(channel.id, 5))

    assert posted == [5]
    assert pipeline.PARTIAL_PROPOSAL in msg.reply.await_args.args[0]
    msg.add_reaction.assert_not_awaited()
    assert [e.outcome for e in exchanges] == ["replied"]
    assert usage() == 5


def test_model_is_told_to_propose_all_changes_at_once(bot, scene):
    _, channel, member = scene
    seen = []

    def fn(messages, info):
        seen.append(info.instructions)
        return say(messages, info)

    run(bot, mention(bot, channel, member), fn)

    assert "同一次回應裡一起呼叫工具" in seen[0]


# ── 503 重試 ──────────────────────────────────────────────


@pytest.fixture
def no_retry_delay(monkeypatch):
    from starDiscord.ai_chat import agent

    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)


def scripted(*steps):
    """依序回應：`503` 丟模型暫時不可用，`tool` 呼叫一次查詢工具，`text` 回文字。回傳（模型函式、已呼叫次數）。"""
    calls = []

    def fn(messages, info):
        step = steps[len(calls)]
        calls.append(step)
        if step == "503":
            raise ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="gemini")
        if step == "tool":
            return ModelResponse(parts=[ToolCallPart("lookup_member_memory", {"user_id": "1"})])
        return say(messages, info)

    return fn, calls


@pytest.mark.parametrize(
    ("steps", "counted"), [(("503", "text"), 1), (("tool", "503", "text"), 2)], ids=["first", "after_tool"]
)
def test_unavailable_request_is_retried_once_and_not_counted(bot, scene, usage, no_retry_delay, steps, counted):
    _, channel, member = scene
    msg = mention(bot, channel, member)
    fn, calls = scripted(*steps)

    run(bot, msg, fn)

    assert calls == list(steps)
    msg.reply.assert_awaited_once()
    msg.add_reaction.assert_not_awaited()
    assert usage() == counted


@pytest.mark.parametrize(
    ("steps", "counted"), [(("503", "503"), 0), (("503", "tool", "503"), 1)], ids=["twice", "second_round"]
)
def test_only_one_retry_per_reply(bot, scene, usage, exchanges, no_retry_delay, steps, counted):
    _, channel, member = scene
    msg = mention(bot, channel, member)
    fn, calls = scripted(*steps)

    run(bot, msg, fn)

    assert calls == list(steps)
    msg.reply.assert_not_awaited()
    msg.add_reaction.assert_awaited_once_with("❌")
    assert [e.outcome for e in exchanges] == ["error"]
    assert usage() == counted


def test_safety_block_on_the_retried_request_is_still_safety(bot, scene, usage, exchanges, no_retry_delay, monkeypatch):
    from starDiscord.ai_chat import safety

    report = AsyncMock()
    patch_seam(monkeypatch, safety, "report_blocked", report)
    _, channel, member = scene
    calls = []

    def unavailable_then_blocked(messages, info):
        calls.append(1)
        if len(calls) == 1:
            raise ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="gemini")
        return safety_block(messages, info)

    run(bot, mention(bot, channel, member), unavailable_then_blocked)

    report.assert_awaited_once()
    assert [e.outcome for e in exchanges] == ["safety_blocked"]
    assert usage() == 1


def test_drain_background_returns_when_task_just_finished(monkeypatch):
    """task 結束到 done callback 執行之間呼叫 `drain_background` 要能返回，不能在不讓出 loop 的迴圈裡空轉。"""
    from starDiscord.ai_chat import pipeline

    gather = asyncio.gather
    calls = []

    def bounded_gather(*args, **kwargs):
        # 空轉時不讓出 loop，`wait_for` 逾時不了；用呼叫次數讓測試失敗而不是掛住
        calls.append(1)
        assert len(calls) < 5, "drain_background 沒讓出 loop 就重複 gather"
        return gather(*args, **kwargs)

    async def noop():
        pass

    async def go():
        task = pipeline._spawn(noop())
        await asyncio.sleep(0)  # task 跑完，done callback 還排在 ready queue
        assert task.done() and task in pipeline._background
        monkeypatch.setattr(pipeline.asyncio, "gather", bounded_gather)
        await pipeline.drain_background()

    asyncio.run(go())
