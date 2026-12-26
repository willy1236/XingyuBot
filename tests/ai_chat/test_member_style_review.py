"""A-24、A-28：相處方式的名稱遮蔽、prompt 引言、值的檢查。"""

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
from tests.ai_chat.fakes import next_guild_id, next_id, patch_seam, quoted, remember, style_of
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


@pytest.mark.parametrize("change", ["rename", "clear"])
def test_given_an_address_used_in_a_reply_when_changed_before_analysis_then_it_is_still_masked(
    bot,
    scene,
    persona_file,
    real_memory,
    analyze,
    change,  # noqa: F811
):
    user, guild = scene.member.id, scene.guild.id
    real_memory.append(user)
    remember(user, guild, address=OLD)
    chat(bot, scene, "明天去哪", extraction=extracting())

    if change == "rename":
        remember(user, guild, address="阿明")
    else:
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


def test_given_an_owner_written_style_then_the_prompt_does_not_claim_the_member_agreed_to_it():
    rendered = member_style.render(member_style.Style(address="阿明", jokes=("週五吃拉麵",)))

    assert not any(claim in rendered for claim in ("約好", "自己", "你們之間"))


@pytest.fixture
def pair(real_memory):
    user, guild = next_id(), next_guild_id()
    real_memory.append(user)
    return user, guild


@pytest.mark.parametrize("bad", ["example.com", "看 example.com/a", "my-site.tw", "foo.zz/x", "10.0.0.1", "阿\x00明"])
def test_given_a_bare_domain_or_nul_when_written_then_both_entries_refuse_it(pair, bad):
    user, guild = pair

    remember(user, guild, add_jokes=[bad, "好梗"])
    with pytest.raises(member_style.Rejected):
        release(memory.add_style, user, guild, "joke", bad)

    assert [i.text for i in release(memory.styles_of, user)] == ["好梗"]


@pytest.mark.parametrize("fine", ["3.5 代目", "Mr.貓", "等等...好", "Dr.Who", "v2.0"])
def test_given_an_ordinary_value_with_dots_when_written_then_it_is_kept(pair, fine):
    user, guild = pair

    release(memory.add_style, user, guild, "joke", fine)

    assert quoted(fine) in style_of(user, guild)


@pytest.mark.parametrize("tone", [["teasing"], {"tone": "teasing"}, 3], ids=["list", "dict", "number"])
def test_given_a_wrongly_typed_tone_when_extracted_then_only_the_tone_is_dropped(pair, tone):
    user, guild = pair

    remember(user, guild, address="阿明", tone=tone)

    assert [(i.kind, i.text) for i in release(memory.styles_of, user)] == [("address", "阿明")]


def test_given_nul_in_a_fact_or_address_when_extracted_then_the_rest_is_written(pair):
    user, guild = pair

    remember(user, guild, facts=["我喜歡\x00貓"], address="阿\x00明", tone="gentle")

    assert [r.content for r in release(memory.list_for, user)] == ["我喜歡貓"]
    assert [i.kind for i in release(memory.styles_of, user)] == ["tone"]
