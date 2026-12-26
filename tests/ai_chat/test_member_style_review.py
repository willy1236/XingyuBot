"""A-24、A-28：相處方式的名稱遮蔽、值的檢查。"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text

from starlib import sqldb
from starlib.ai_chat import member_style, memory
from tests.ai_chat.analytics import Clock
from tests.ai_chat.fakes import next_guild_id, next_id, patch_seam, remember
from tests.ai_chat.test_memory import handle, persona_file, scene, trigger, user  # noqa: F401  (fixtures)
from tests.ai_chat.test_topics import Analyzer, all_topics, clean_db  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("real_memory", "real_log")

OLD = "月光船長"


def release(fn, *args):
    try:
        return fn(*args)
    finally:
        sqldb.release_session()


@pytest.fixture
def analyze(monkeypatch, clean_db):  # noqa: F811
    """把紀錄的時間改成一小時前後跑一次話題分析，回傳（送出的內容, 存下的摘要）。"""
    from starlib.ai_chat import model, topics

    analyzer = Analyzer()
    analyzer.result = {**analyzer.result, "summary": f"{OLD}問好"}
    patch_seam(monkeypatch, model, "memory_model", lambda: analyzer.model)
    monkeypatch.setattr(topics, "memory_model", lambda: analyzer.model, raising=False)
    clock = Clock(monkeypatch, topics)

    def run() -> tuple[str, str]:
        with sqldb.engine.begin() as conn:
            # `Clock` 的偏移跨測試累加，時間要照它算，否則紀錄會超過保存期限
            conn.execute(text("UPDATE ai_chat.ai_message_log SET at = :at"), {"at": clock.now() - timedelta(hours=1)})
        asyncio.run(topics.run_once(lambda g, u: []))
        [prompt] = analyzer.prompts
        [topic] = all_topics()
        return prompt, topic["summary"]

    return run


def chat(bot, scene, said: str, *, extraction: FunctionModel):
    from starDiscord.ai_chat.agent import reply_agent

    msg, _ = trigger(bot, scene, said)
    reply = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart(f"好的{OLD}")]))
    with reply_agent.override(model=reply), memory.extract_agent.override(model=extraction):
        handle(bot, msg)


def extracting(*, delay: float = 0, **fields) -> FunctionModel:
    async def respond(messages, info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(delay)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, fields)])

    return FunctionModel(respond)


def test_given_an_address_renamed_around_the_reply_when_analyzed_then_the_one_in_the_prompt_is_masked(
    monkeypatch,
    bot,
    scene,
    persona_file,
    real_memory,
    analyze,  # noqa: F811
):
    """甲 → 回覆前改成乙（進 prompt 的那個）→ 讀完 prompt 段落後立刻改成丙 → 清除。"""
    user, guild = scene.member.id, scene.guild.id
    real_memory.append(user)
    release(memory.add_style, user, guild, "address", "船長甲")

    def then_rename(fn, new: str):
        pending = [new]

        def wrapped(*args):
            result = fn(*args)
            if pending:
                release(memory.add_style, user, guild, "address", pending.pop())
            return result

        return wrapped

    with monkeypatch.context() as patch:
        patch.setattr(memory, "addresses_in_guild", then_rename(memory.addresses_in_guild, OLD))
        patch.setattr(memory, "style_for", then_rename(memory.style_for, "船長丙"))
        chat(bot, scene, "明天去哪", extraction=extracting())
    release(memory.delete_all, user)

    prompt, summary = analyze()
    assert "明天去哪" in prompt
    assert OLD not in prompt and OLD not in summary, (prompt, summary)


@pytest.mark.parametrize("delay", [0, 0.5], ids=["before-record", "after-record"])
def test_given_an_address_extracted_from_the_message_when_cleared_before_analysis_then_it_is_masked(
    bot,
    scene,
    persona_file,
    real_memory,
    analyze,
    delay,  # noqa: F811
):
    user = scene.member.id
    real_memory.append(user)

    chat(bot, scene, f"以後叫我{OLD}", extraction=extracting(delay=delay, address=OLD))
    release(memory.delete_all, user)

    prompt, summary = analyze()
    assert "以後叫我" in prompt
    assert OLD not in prompt and OLD not in summary, (prompt, summary)


@pytest.fixture
def pair(real_memory):
    user, guild = next_id(), next_guild_id()
    real_memory.append(user)
    return user, guild


@pytest.mark.parametrize(
    "bad", ["跟 @everyone 打招呼", "example.de", "阿\x00明"], ids=["mention", "bare-domain", "nul"]
)
def test_given_a_mention_bare_domain_or_nul_when_written_then_both_entries_refuse_it(pair, bad):
    user, guild = pair

    remember(user, guild, add_jokes=[bad, "Mr.Chen"])
    with pytest.raises(member_style.Rejected):
        release(memory.add_style, user, guild, "joke", bad)

    assert [i.text for i in release(memory.styles_of, user)] == ["Mr.Chen"]
