"""A-08：成員記憶——`starlib.ai_chat.memory` 的抽取、上限、記憶 context，`tools/member_memory.py` 的
`lookup_member_memory`，以及管線上的背景抽取（回覆不等抽取）、記憶提示補在回覆上、抽取失敗與逾時、
抽取輸入不含頻道其他訊息、跨伺服器記憶經 tool 取回。

記憶走真的測試資料庫（conftest 的 `real_memory` 收集用到的成員 ID，結束時刪掉）；抽取 agent 以
`memory.extract_agent.override(model=FunctionModel(...))` 注入，不綁定模型名稱（實作用 `MEMORY_MODEL_NAME`，與主回覆分開）。
背景抽取的等待接縫：`await pipeline.drain_background()` 等到管線開出的背景 task 全部結束；
逾時接縫：`pipeline.EXTRACT_TIMEOUT_SECONDS`（秒，測試 monkeypatch 成很小的值）。

不能自動測（模型行為，要用真模型手動驗）：
- 本人在別的伺服器問起時「答得出來」、沒問起時「不提起」：這裡只驗證其他伺服器的記憶不在 prompt、模型呼叫 tool 時取得到。
- 別人陳述關於 A 的事不被當成事實抽取：這裡只驗證抽取結果一律記在發話者名下，不會寫到其他成員。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text

from starDiscord.ai_chat.pipeline import Handling
from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    call_text,
    make_bot,
    make_channel,
    make_guild,
    make_member,
    make_message,
    next_guild_id,
    next_id,
)

pytestmark = pytest.mark.usefixtures("real_memory")

MEMORY_HINT = "我記住了，可以用 `/memory` 管理"
OTHER_GUILDS_HEADER = "其他伺服器（只有本人問起時才使用，不要主動提起）"
NO_DATA = "沒有這位成員在本伺服器的資料"


class ExtractSpy:
    """抽取 agent 的模型替身：回傳指定的記憶串列或丟例外，記錄每次看到的文字。

    `hold=True` 時模型呼叫停在 `release()` 之前，用來確認回覆不等抽取；`delay` 秒數用來觸發逾時。
    """

    def __init__(
        self,
        facts: list[str] | None = None,
        error: BaseException | None = None,
        *,
        hold: bool = False,
        delay: float = 0,
    ):
        self.facts = facts or []
        self.error = error
        self.hold = hold
        self.delay = delay
        self.started = False
        self._gate: asyncio.Event | None = None
        self.seen: list[str] = []
        self.model = FunctionModel(self._fn)

    def release(self) -> None:
        self.hold = False
        if self._gate is not None:
            self._gate.set()

    async def _fn(self, messages, info: AgentInfo) -> ModelResponse:
        self.started = True
        if self.hold:
            self._gate = asyncio.Event()
            await self._gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        texts = [info.instructions or ""]
        for m in messages:
            for p in getattr(m, "parts", []):
                content = getattr(p, "content", None)
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    texts.extend(c for c in content if isinstance(c, str))
        self.seen.append("\n".join(texts))
        if self.error is not None:
            raise self.error
        if info.output_tools:
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"response": self.facts})])
        return ModelResponse(parts=[TextPart(json.dumps(self.facts, ensure_ascii=False))])


def extract_override(spy: ExtractSpy):
    from starlib.ai_chat import memory

    return memory.extract_agent.override(model=spy.model)


def extract(spy: ExtractSpy, speaker_id: int, guild_id: int, said: str, replied_bot_text: str | None = None) -> bool:
    from starlib.ai_chat import memory

    with extract_override(spy):
        return asyncio.run(memory.extract(speaker_id, guild_id, said, replied_bot_text))


def add_memory(user_id: int, guild_id: int, content: str, *, minutes_ago: float = 0) -> None:
    with real_sqldb.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ai_chat.ai_memory (user_id, content, source_guild_id, created_at) VALUES (:u, :c, :g, :at)"
            ),
            {"u": user_id, "c": content, "g": guild_id, "at": nowtz() - timedelta(minutes=minutes_ago)},
        )


def memories(user_id: int) -> list[tuple[str, int]]:
    with real_sqldb.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT content, source_guild_id FROM ai_chat.ai_memory WHERE user_id = :u ORDER BY created_at, id"),
            {"u": user_id},
        ).all()
    return [(r.content, r.source_guild_id) for r in rows]


def context_for(speaker_id: int, guild_id: int) -> str | None:
    from starlib.ai_chat import memory

    try:
        return memory.context_for(speaker_id, guild_id)
    finally:
        real_sqldb.release_session()


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


# ── 抽取 ──────────────────────────────────────────────────


class TestExtract:
    def test_writes_facts_under_speaker_with_source_guild(self, user):
        guild = next_guild_id()

        assert extract(ExtractSpy(["我最喜歡玩 LOL"]), user, guild, "我最喜歡玩 LOL") is True

        assert memories(user) == [("我最喜歡玩 LOL", guild)]

    def test_nothing_extracted_returns_false(self, user):
        assert extract(ExtractSpy([]), user, next_guild_id(), "今天天氣不錯") is False
        assert memories(user) == []

    def test_input_has_trigger_replied_bot_text_and_existing_memories(self, user):
        guild = next_guild_id()
        add_memory(user, guild, "我養了一隻貓")
        spy = ExtractSpy([])

        extract(spy, user, guild, "我最喜歡玩 LOL", "你平常玩什麼遊戲？")

        [seen] = spy.seen
        assert "我最喜歡玩 LOL" in seen
        assert "你平常玩什麼遊戲？" in seen
        assert "我養了一隻貓" in seen, "現有記憶要放進輸入，避免重複抽取"

    def test_statement_about_other_member_is_never_stored_under_them(self, real_memory):
        """B 說「A 最近被甩了」：抽取結果只會記在 B（發話者）名下，A 的記憶不會多出這條。"""
        a, b = next_id(), next_id()
        real_memory.extend([a, b])
        guild = next_guild_id()

        extract(ExtractSpy(["A 最近被甩了"]), b, guild, f"<@{a}> 最近被甩了")

        assert memories(a) == []

    def test_prompt_has_only_latest_30_memories(self, user):
        guild = next_guild_id()
        for i in range(35):
            add_memory(user, guild, f"記憶編號{i:02d}", minutes_ago=100 - i)
        spy = ExtractSpy([])

        extract(spy, user, guild, "今天天氣不錯")

        [seen] = spy.seen
        assert all(f"記憶編號{i:02d}" in seen for i in range(5, 35))
        assert not any(f"記憶編號{i:02d}" in seen for i in range(5))

    def test_exact_duplicate_of_existing_memory_is_not_written(self, user):
        guild = next_guild_id()
        add_memory(user, guild, "我最喜歡玩 LOL")

        assert extract(ExtractSpy(["我最喜歡玩 LOL"]), user, guild, "我最喜歡玩 LOL") is False

        assert memories(user) == [("我最喜歡玩 LOL", guild)]

    def test_duplicates_within_output_written_once(self, user):
        guild = next_guild_id()

        assert extract(ExtractSpy(["我養了一隻貓", "我養了一隻貓"]), user, guild, "我養了一隻貓") is True

        assert memories(user) == [("我養了一隻貓", guild)]

    def test_dedup_is_exact_string_only(self, user):
        guild = next_guild_id()
        add_memory(user, guild, "我最喜歡玩 LOL")

        extract(ExtractSpy(["我最喜歡玩LOL"]), user, guild, "我最喜歡玩LOL")

        assert sorted(c for c, _ in memories(user)) == ["我最喜歡玩 LOL", "我最喜歡玩LOL"]

    def test_tokens_recorded_without_counting_a_call(self, user, monkeypatch):
        from starlib.ai_chat import memory, quota

        calls = []

        def spy(guild_id, user_id, tokens, *, count_call):
            calls.append((guild_id, user_id, tokens, count_call))

        original = quota.record
        monkeypatch.setattr(quota, "record", spy)
        if getattr(memory, "record", None) is original:
            monkeypatch.setattr(memory, "record", spy)
        guild = next_guild_id()

        extract(ExtractSpy(["我最喜歡玩 LOL"]), user, guild, "我最喜歡玩 LOL")

        assert len(calls) == 1, calls
        g, u, tokens, count_call = calls[0]
        assert (g, u, count_call) == (guild, user, False)
        assert tokens > 0

    def test_keeps_at_most_100_and_drops_oldest(self, user):
        guild = next_guild_id()
        for i in range(100):
            add_memory(user, guild, f"舊記憶 {i}", minutes_ago=1000 - i)

        extract(ExtractSpy(["最新的記憶"]), user, guild, "最新的記憶")

        contents = [c for c, _ in memories(user)]
        assert len(contents) == 100
        assert "舊記憶 0" not in contents
        assert "舊記憶 1" in contents
        assert "最新的記憶" in contents


# ── 記憶 context ──────────────────────────────────────────


class TestContextFor:
    def test_none_without_memories(self, user):
        assert context_for(user, next_guild_id()) is None

    def test_only_this_guild_memories_are_included(self, user):
        x, y = next_guild_id(), next_guild_id()
        add_memory(user, x, "我最喜歡玩 LOL")
        add_memory(user, y, "我住在台中")

        rendered = context_for(user, y)

        assert rendered is not None
        assert "我住在台中" in rendered
        assert "我最喜歡玩 LOL" not in rendered

    def test_none_with_only_other_guild_memories(self, user):
        add_memory(user, next_guild_id(), "我最喜歡玩 LOL")

        assert context_for(user, next_guild_id()) is None

    def test_proactive_only_this_guild(self, user):
        x, y = next_guild_id(), next_guild_id()
        add_memory(user, x, "我最喜歡玩 LOL")
        add_memory(user, y, "我住在台中")

        rendered = context_for(user, y)

        assert rendered is not None and "我住在台中" in rendered
        assert "我最喜歡玩 LOL" not in rendered
        assert OTHER_GUILDS_HEADER not in rendered

    def test_proactive_without_this_guild_memories_is_none(self, user):
        add_memory(user, next_guild_id(), "我最喜歡玩 LOL")

        assert context_for(user, next_guild_id()) is None

    def test_other_members_memories_not_included(self, real_memory):
        a, b = next_id(), next_id()
        real_memory.extend([a, b])
        guild = next_guild_id()
        add_memory(b, guild, "B 的祕密")

        assert context_for(a, guild) is None


class TestMemoriesInGuild:
    def test_only_source_guild(self, user):
        from starlib.ai_chat import memory

        x, y = next_guild_id(), next_guild_id()
        add_memory(user, x, "我最喜歡玩 LOL")
        add_memory(user, y, "我住在台中")

        try:
            assert memory.memories_in_guild(user, x) == ["我最喜歡玩 LOL"]
        finally:
            real_sqldb.release_session()


# ── lookup_member_memory ──────────────────────────────────


def lookup_tool():
    from starDiscord.ai_chat.tools import member_memory

    tools = [t for t in member_memory.TOOLS if t.name == "lookup_member_memory"]
    assert len(tools) == 1, [t.name for t in member_memory.TOOLS]
    return tools[0]


def lookup(guild, asker, user_id: str) -> str:
    from starDiscord.ai_chat.agent import ChatDeps

    bot = make_bot()
    channel = make_channel(guild)
    trigger = make_message(channel, asker, "他喜歡玩什麼？")
    ctx = SimpleNamespace(deps=ChatDeps(bot=bot, guild=guild, channel=channel, speaker=asker, trigger=trigger))

    async def go():
        result = lookup_tool().function(ctx, user_id=user_id)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(go())


class TestLookupMemberMemory:
    def test_user_id_param_is_string(self):
        schema = lookup_tool().tool_def.parameters_json_schema
        assert schema["properties"]["user_id"]["type"] == "string"

    def test_same_guild_memory_is_returned(self, real_memory):
        a = next_id()
        real_memory.append(a)
        guild_x = make_guild(make_bot())
        add_memory(a, guild_x.id, "我最喜歡玩 LOL")

        assert "我最喜歡玩 LOL" in lookup(guild_x, make_member(guild_x), str(a))

    def test_other_guild_memory_is_not_returned(self, real_memory):
        a = next_id()
        real_memory.append(a)
        guild_x, guild_y = make_guild(make_bot()), make_guild(make_bot())
        add_memory(a, guild_x.id, "我最喜歡玩 LOL")

        result = lookup(guild_y, make_member(guild_y), str(a))

        assert "我最喜歡玩 LOL" not in result
        assert result == NO_DATA

    def test_unknown_member(self):
        guild = make_guild(make_bot())

        assert lookup(guild, make_member(guild), str(next_id())) == NO_DATA

    def test_bad_user_id_returns_message_instead_of_raising(self):
        guild = make_guild(make_bot())

        assert isinstance(lookup(guild, make_member(guild), "not-a-number"), str)


# ── 管線 ──────────────────────────────────────────────────


@pytest.fixture
def persona_file(tmp_path, monkeypatch):
    from starlib.ai_chat import persona

    path = tmp_path / "persona.md"
    path.write_text("# 星羽\n\n測試用的角色設定。\n", encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield path
    persona._persona.cache_clear()


def handle(bot, message) -> bool:
    """跑完管線再等背景抽取結束（同一個 event loop）。"""
    from starDiscord.ai_chat import pipeline

    async def go():
        handled = await pipeline.handle_message(bot, message)
        await pipeline.drain_background()
        return handled

    return asyncio.run(go())


def with_sent_reply(message):
    """讓 `message.reply` 回傳一則可以 `edit` 的 bot 訊息。"""
    sent = MagicMock(spec=discord.Message)
    sent.id = next_id()
    sent.channel = message.channel
    sent.guild = message.guild
    sent.edit = AsyncMock()
    message.reply = AsyncMock(return_value=sent)
    return sent


def reply_text(message) -> str:
    message.reply.assert_awaited_once()
    return call_text(message.reply.await_args)


def edited_texts(sent) -> list[str]:
    return [call_text(c) or "" for c in sent.edit.await_args_list]


@pytest.fixture
def scene(bot, enable_ai, user):
    guild = make_guild(bot)
    enable_ai(guild.id)
    channel = make_channel(guild)
    member = make_member(guild, user_id=user)
    return SimpleNamespace(guild=guild, channel=channel, member=member)


def trigger(bot, scene, said: str):
    msg = make_message(scene.channel, scene.member, f"{bot.user.mention} {said}", mentions=[bot.user])
    return msg, with_sent_reply(msg)


class TestPipeline:
    def test_reply_is_sent_before_extraction_finishes(self, bot, model, scene, persona_file):
        from starDiscord.ai_chat import pipeline

        msg, sent = trigger(bot, scene, "我最喜歡玩 LOL")
        spy = ExtractSpy(["我最喜歡玩 LOL"], hold=True)

        async def go():
            with extract_override(spy):
                await pipeline.handle_message(bot, msg)
                replied_while_extracting = msg.reply.await_count == 1
                spy.release()
                await pipeline.drain_background()
            return replied_while_extracting

        assert asyncio.run(go()) is True, "回覆不等抽取"
        assert memories(scene.member.id) == [("我最喜歡玩 LOL", scene.guild.id)]

    def test_first_memory_edits_reply_with_hint_then_never_again(self, bot, model, scene, real_notices, persona_file):
        real_notices.append(scene.member.id)
        results = []
        for fact in ("我最喜歡玩 LOL", "我養了一隻貓"):
            msg, sent = trigger(bot, scene, fact)
            with extract_override(ExtractSpy([fact])):
                handle(bot, msg)
            results.append((reply_text(msg), edited_texts(sent)))

        (first_reply, first_edits), (second_reply, second_edits) = results
        assert MEMORY_HINT not in first_reply, "提示在抽取完成後才編輯補上"
        assert first_edits == [f"{first_reply}\n-# {MEMORY_HINT}"]
        assert MEMORY_HINT not in second_reply
        assert second_edits == []

    def test_no_new_memory_no_edit(self, bot, model, scene, real_notices, persona_file):
        real_notices.append(scene.member.id)
        msg, sent = trigger(bot, scene, "你好")

        with extract_override(ExtractSpy([])):
            handle(bot, msg)

        assert MEMORY_HINT not in reply_text(msg)
        sent.edit.assert_not_awaited()

    def test_extract_failure_still_replies_without_x(self, bot, model, scene, persona_file, caplog):
        msg, sent = trigger(bot, scene, "我最喜歡玩 LOL")

        with caplog.at_level(logging.WARNING), extract_override(ExtractSpy(error=RuntimeError("gemma down"))):
            assert handle(bot, msg) is Handling.RESPONDED

        assert reply_text(msg).startswith(model.reply)
        msg.add_reaction.assert_not_awaited()
        sent.edit.assert_not_awaited()
        assert any(r.levelno >= logging.WARNING for r in caplog.records), "抽取失敗要記 log"

    def test_extract_timeout_only_logs(self, bot, model, scene, persona_file, monkeypatch, caplog):
        from starDiscord.ai_chat import pipeline

        monkeypatch.setattr(pipeline, "EXTRACT_TIMEOUT_SECONDS", 0.05)
        msg, sent = trigger(bot, scene, "我最喜歡玩 LOL")

        with caplog.at_level(logging.WARNING), extract_override(ExtractSpy(["我最喜歡玩 LOL"], delay=5)):
            assert handle(bot, msg) is Handling.RESPONDED

        assert reply_text(msg).startswith(model.reply)
        msg.add_reaction.assert_not_awaited()
        sent.edit.assert_not_awaited()
        assert memories(scene.member.id) == []
        assert any(r.levelno >= logging.WARNING for r in caplog.records), "逾時要記 log"

    def test_extract_input_excludes_other_channel_messages(self, bot, model, scene, persona_file):
        channel = scene.channel
        bystander = make_member(scene.guild, name="路人")
        make_message(channel, bystander, "其他人的祕密")
        bot_said = make_message(channel, scene.guild.me, "你平常玩什麼遊戲？")
        msg = make_message(channel, scene.member, "我最喜歡玩 LOL", reply_to=bot_said)
        with_sent_reply(msg)
        spy = ExtractSpy([])

        with extract_override(spy):
            handle(bot, msg)

        [seen] = spy.seen
        assert "我最喜歡玩 LOL" in seen
        assert "你平常玩什麼遊戲？" in seen
        assert "其他人的祕密" not in seen
        assert "其他人的祕密" in model.seen_text(), "主回覆仍看得到頻道訊息（對照組）"

    def test_other_guild_memory_reaches_reply_only_through_recall_tool(self, bot, scene, persona_file):
        """A-08：A 在伺服器 X 說過的事不在 prompt 裡，A 在伺服器 Y 問起時經 tool 取回並進入回覆。"""
        add_memory(scene.member.id, next_guild_id(), "我最喜歡玩 LOL")
        msg, _ = trigger(bot, scene, "我喜歡玩什麼？")
        instructions: list[str] = []

        def respond(messages, info: AgentInfo) -> ModelResponse:
            instructions.append(info.instructions or "")
            returns = [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if not returns:
                return ModelResponse(parts=[ToolCallPart("recall_my_memories", {})])
            return ModelResponse(parts=[TextPart(returns[0])])

        from starDiscord.ai_chat.agent import reply_agent

        with reply_agent.override(model=FunctionModel(respond)), extract_override(ExtractSpy([])):
            handle(bot, msg)

        assert "我最喜歡玩 LOL" not in instructions[0]
        assert "我最喜歡玩 LOL" in reply_text(msg)
