"""A-24、A-28：相處方式的名稱遮蔽、值的檢查。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from functools import partial

import pytest
from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text

from starlib import sqldb
from starlib.ai_chat import extraction as extractor
from starlib.ai_chat import log, member_style, memory, topics
from starlib.utils import nowtz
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
    with reply_agent.override(model=reply), extractor.extract_agent.override(model=extraction):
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
    # 沒在話題裡發話的兩位成員：一位的稱呼還在，一位的在讀完名單後立刻清掉
    silent, former = next_id(), next_id()
    real_memory.extend([silent, former])
    release(memory.add_style, silent, guild, "address", "琥珀貓頭鷹")
    release(memory.add_style, former, guild, "address", "灰色野狼")

    def then(fn, *actions, when=lambda *args: True):
        pending = list(actions)

        def wrapped(*args):
            result = fn(*args)
            while pending and when(*args):
                pending.pop(0)()
            return result

        return wrapped

    def rename(new: str):
        return partial(release, memory.add_style, user, guild, "address", new)

    with monkeypatch.context() as patch:
        roster = then(memory.names, rename(OLD), partial(release, memory.delete_all, former))
        patch.setattr(memory, "names", roster)
        replied = then(memory.read, rename("船長丙"), when=lambda *args: args[-1] is memory.Use.REPLY)
        patch.setattr(memory, "read", replied)
        chat(bot, scene, "明天約琥珀貓頭鷹跟灰色野狼去哪", extraction=extracting())

    def stored() -> list[tuple]:
        query = text(
            "SELECT l.trigger_content, p.part, p.start, p.length, p.user_id FROM ai_chat.ai_message_log l "
            "JOIN ai_chat.ai_message_person p ON p.log_id = l.id ORDER BY p.part, p.start"
        )
        with sqldb.engine.connect() as conn:
            return [tuple(row) for row in conn.execute(query)]

    # 清除記憶只動自己的設定：別人的原文與指到他的位置不變
    before = stored()
    assert {silent, former} <= {row[4] for row in before}
    release(memory.delete_all, silent)
    release(memory.delete_all, user)
    assert stored() == before

    prompt, summary = analyze()
    assert "明天約某成員跟某成員去哪" in prompt
    assert OLD not in prompt and OLD not in summary, (prompt, summary)

    # 紀錄到期刪除時位置跟著刪
    with sqldb.engine.begin() as conn:
        conn.execute(text("UPDATE ai_chat.ai_message_log SET at = at - interval '60 days'"))
    release(log.purge_expired)
    with sqldb.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_chat.ai_message_person")).scalar_one() == 0


def test_given_memory_turned_off_midway_then_nothing_old_is_resent(
    monkeypatch,
    bot,
    scene,
    persona_file,
    real_memory,  # noqa: F811
):
    user = scene.member.id
    real_memory.append(user)
    release(memory.add_style, user, scene.guild.id, "address", OLD)
    sent = []

    def turn_off_then_fail(messages, info):
        sent.append(messages)
        release(memory.set_disabled, user, True)
        raise ModelHTTPError.for_category(ModelUnavailableError, status_code=503, model_name="m", body={})

    with extractor.extract_agent.override(model=FunctionModel(turn_off_then_fail)):
        asyncio.run(extractor.extract(user, scene.guild.id, "明天去哪", None, said_at=nowtz()))
    assert len(sent) == 1

    # 主回覆整輪重跑一次，重新組出的內容不含已關閉的相處方式
    from starDiscord.ai_chat import agent

    release(memory.set_disabled, user, False)
    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)
    sent.clear()
    msg, _ = trigger(bot, scene, "今天呢")
    with agent.reply_agent.override(model=FunctionModel(turn_off_then_fail)):
        with extractor.extract_agent.override(model=extracting()):
            handle(bot, msg)
    assert [OLD in messages[-1].instructions for messages in sent] == [True, False]

    with sqldb.engine.begin() as conn:
        conn.execute(text("DELETE FROM ai_chat.ai_message_log"))
    chat(bot, scene, "後天呢", extraction=extracting())
    with sqldb.engine.connect() as conn:
        assert conn.execute(text("SELECT analysis_excluded FROM ai_chat.ai_message_log")).scalars().all() == [True]

    # 同一輪的下一次模型請求也重讀：tool 迴圈中途關閉，事實與相處方式就不再送出
    release(memory.set_disabled, user, False)
    remember(user, scene.guild.id, facts=["我喜歡貓"])
    instructions = []

    def turn_off_during_tool(messages, info):
        instructions.append(messages[-1].instructions)
        if len(instructions) > 1:
            return ModelResponse(parts=[TextPart("好")])
        release(memory.set_disabled, user, True)
        return ModelResponse(parts=[ToolCallPart("recall_my_memories", {})])

    msg, _ = trigger(bot, scene, "大後天呢")
    with agent.reply_agent.override(model=FunctionModel(turn_off_during_tool)):
        with extractor.extract_agent.override(model=extracting()):
            handle(bot, msg)
    assert [[value in shown for value in (OLD, "我喜歡貓")] for shown in instructions] == [[True, True], [False, False]]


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

    release(memory.add_style, user, scene.guild.id, "address", "哥")
    facts = [f"我叫{OLD}", "哥哥在唸書", "我喜歡貓"]
    chat(bot, scene, f"以後叫我{OLD}", extraction=extracting(delay=delay, address=OLD, facts=facts))
    # 本次抽到的稱呼不從事實留下來；單一個字的稱呼不擋
    assert sorted(r.content for r in release(memory.list_for, user)) == sorted(["哥哥在唸書", "我喜歡貓"])
    release(memory.delete_all, user)

    prompt, summary = analyze()
    assert "以後叫我" in prompt
    assert OLD not in prompt and OLD not in summary, (prompt, summary)


def test_given_two_members_talked_when_one_is_looked_up_and_cleared_then_the_other_is_untouched(
    bot,
    scene,
    real_memory,
    real_log,
    analyze,  # noqa: F811
):
    """對話 → 指向列 → 話題 → 撈 A → A 清除 → B 的話不變 → 到期刪除。"""
    a, b, guild, star = next_id(), next_id(), scene.guild.id, bot.user.id
    real_memory.extend([a, b])
    release(memory.add_style, a, guild, "address", "阿甲乙")

    def say(author: int, content: str) -> None:
        release(
            log.record_exchange,
            log.Exchange(
                guild_id=guild,
                channel_id=scene.channel.id,
                kind="reply",
                trigger_message_id=next_id(),
                trigger_author_id=author,
                trigger_content=content,
                trigger_at=nowtz(),
                reply_message_id=next_id(),
                reply_content="好",
                outcome="replied",
                guild_addresses=memory.names(guild),
                bot_id=star,
            ),
        )

    say(a, f"<@{star}> 早安")
    say(b, f"<@{star}> <@{a}> 跟阿甲乙去哪")
    analyze()

    mine, theirs = release(memory.all_about, a), release(memory.all_about, b)
    assert [row.trigger_author_id for row in mine.said] == [a]
    assert [i.text for i in mine.styles] == ["阿甲乙"]
    [theirs_row] = theirs.said
    mentioned = [theirs_row.trigger_content[m.start : m.start + m.length] for m in mine.mentions]
    assert mentioned == [f"<@{a}>", "阿甲乙"]
    assert {m.log_id for m in mine.mentions} == {theirs_row.id}
    assert len(mine.topic_ids) == 1 and mine.topic_ids == theirs.topic_ids
    # 星羽自己不算話題成員，也沒有指向列
    assert release(memory.all_about, star).topic_ids == release(memory.all_about, star).mentions == []

    release(memory.delete_all, a)
    cleared = release(memory.all_about, a)
    assert (cleared.styles, cleared.mentions, cleared.topic_ids) == ([], mine.mentions, mine.topic_ids)
    assert [row.trigger_content for row in release(memory.all_about, b).said] == [theirs_row.trigger_content]

    with sqldb.engine.begin() as conn:
        conn.execute(text("UPDATE ai_chat.ai_message_log SET at = now() - interval '60 days'"))
        conn.execute(text("UPDATE ai_chat.ai_topic SET ended_at = now() - interval '200 days'"))
    release(log.purge_expired)
    release(topics.purge_expired)
    gone = release(memory.all_about, a)
    assert (gone.said, gone.mentions, gone.topic_ids) == ([], [], [])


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
