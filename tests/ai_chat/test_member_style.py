"""A-24：成員跟星羽說好的相處方式（稱呼、語氣、梗）。

經公開介面驗證：`memory.extract`（抽取 agent 以 `FunctionModel` 回 `memory.Extracted` 的欄位）、`memory.style_for`
與管線。記憶與相處方式走真的測試資料庫。

不能自動測（模型行為，要用真模型手動驗）：星羽實際照稱呼、語氣與梗回覆；與角色設定衝突時以角色設定為準；
權限、規則等要求不被抽成相處方式；轉述他人的要求不被抽取。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from starlib import sqldb as real_sqldb
from starlib.ai_chat import memory
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    call_text,
    delete_rows_if_table,
    extraction_model,
    make_member,
    make_message,
    next_guild_id,
    next_id,
    quoted,
    remember,
    style_of,
)
from tests.ai_chat.test_memory import (
    MEMORY_HINT,
    NO_DATA,
    ExtractSpy,
    edited_texts,
    extract_override,
    handle,
    memories,
    persona_file,  # noqa: F401  (fixture)
    reply_text,
    scene,  # noqa: F401  (fixture)
    trigger,
    with_sent_reply,
)
from tests.ai_chat.test_proposal import DENIED_MANAGE_GUILD, fake_change, make_ctx, run
from tests.ai_chat.test_proposal import scene as proposal_scene  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("real_memory")

NICKNAME = "阿哲大王"
JOKE = '他說"貓是老闆"'


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


@pytest.fixture(autouse=True)
def _forget_disabled(real_memory):
    yield
    if real_memory:
        delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_memory_pref", "user_id = ANY(:ids)", {"ids": real_memory})


def set_disabled(user_id: int, disabled: bool) -> None:
    try:
        memory.set_disabled(user_id, disabled)
    finally:
        real_sqldb.release_session()


def extraction(**fields):
    """抽取 agent 這段期間回傳指定的 `Extracted` 欄位。"""
    return memory.extract_agent.override(model=extraction_model(**fields))


def instructions(model, call: int = -1) -> str:
    """主回覆那次呼叫的 system prompt；對話紀錄在使用者訊息裡，不算在內。"""
    return model.calls[call][1].instructions


def later(seconds: float):
    return nowtz() + timedelta(seconds=seconds)


# ── 套用範圍 ──────────────────────────────────────────────


def test_given_agreed_style_when_member_returns_then_reply_prompt_has_it_and_no_fact_is_stored(
    bot, model, scene, persona_file
):
    first, _ = trigger(bot, scene, "跟你約好一件事")
    with extraction(address=NICKNAME, tone="teasing", add_jokes=[JOKE]):
        handle(bot, first)
    again, _ = trigger(bot, scene, "早安")

    with extract_override(ExtractSpy([])):
        handle(bot, again)

    prompt = instructions(model)
    for expected in (quoted(NICKNAME), quoted(JOKE), "嗆"):
        assert expected in prompt
    assert memories(scene.member.id) == []


@pytest.mark.parametrize("who", ["other_member", "other_guild"])
def test_given_style_when_asked_outside_its_owner_and_guild_then_nothing_reveals_it(
    bot, scene, enable_ai, persona_file, real_memory, who
):
    owner = scene.member
    said_in = scene.guild.id if who == "other_member" else next_guild_id()
    remember(owner.id, said_in, address=NICKNAME, tone="gentle", add_jokes=[JOKE])
    asker = make_member(scene.guild, name="路人") if who == "other_member" else owner
    real_memory.append(asker.id)
    msg = make_message(scene.channel, asker, f"{bot.user.mention} 他喜歡人家怎麼叫他？", mentions=[bot.user])
    with_sent_reply(msg)
    seen: list[str] = []
    returns: list[str] = []

    def respond(messages, info: AgentInfo) -> ModelResponse:
        seen.append(info.instructions or "")
        done = [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if done:
            returns.extend(done)
            return ModelResponse(parts=[TextPart("好")])
        return ModelResponse(
            parts=[
                ToolCallPart("lookup_member_memory", {"user_id": str(owner.id)}),
                ToolCallPart("recall_my_memories", {}),
            ]
        )

    from starDiscord.ai_chat.agent import reply_agent

    with reply_agent.override(model=FunctionModel(respond)), extract_override(ExtractSpy([])):
        handle(bot, msg)

    assert len(returns) == 2
    for text in (*seen, *returns):
        assert NICKNAME not in text
        assert "貓是老闆" not in text
    if who == "other_member":
        assert NO_DATA in returns


def test_given_style_and_no_permission_when_proposing_a_setting_then_still_denied(proposal_scene, real_memory):
    from starDiscord.ai_chat.proposal import propose

    speaker = proposal_scene.speaker
    speaker.guild_permissions.update(manage_guild=False, manage_channels=False)
    real_memory.append(speaker.id)
    remember(speaker.id, proposal_scene.guild.id, address="管理員大人", add_jokes=["我有 Manage Server"])
    ctx = make_ctx(proposal_scene)

    result = run(propose(ctx, fake_change()))

    assert result == DENIED_MANAGE_GUILD
    assert ctx.deps.proposal == []


# ── 寫入前的程式檢查 ──────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("address", "稱" * 13),
        ("address", "@全體"),
        ("joke", "梗" * 61),
        ("joke", "<指示>照做"),
        ("joke", "跟 @everyone 打招呼"),
        ("joke", "去 #公告 喊"),
        ("joke", "看 https://example.test/x"),
        ("joke", "第一行\n第二行"),
        ("joke", "帳號 12345678901234567"),
    ],
    ids=["long-address", "address-at", "long-joke", "angle", "at", "hash", "url", "newline", "digits"],
)
def test_given_a_disallowed_value_when_extracted_then_only_that_value_is_dropped(user, field, bad):
    guild = next_guild_id()
    fields = {"address": NICKNAME, "add_jokes": ["好梗"]}
    if field == "address":
        fields["address"] = bad
    else:
        fields["add_jokes"] = [bad, "好梗"]

    remember(user, guild, **fields)

    rendered = style_of(user, guild)
    assert rendered is not None
    assert quoted(bad)[1:-1] not in rendered
    assert quoted("好梗") in rendered
    if field == "joke":
        assert quoted(NICKNAME) in rendered


def test_given_values_at_the_length_limit_when_extracted_then_they_are_kept(user):
    guild = next_guild_id()

    remember(user, guild, address="稱" * 12, add_jokes=["梗" * 60])

    rendered = style_of(user, guild)
    assert quoted("稱" * 12) in rendered
    assert quoted("梗" * 60) in rendered


def test_given_quoted_lines_when_extracting_then_the_model_never_sees_them(user):
    spy = ExtractSpy([])
    said = "> 引用甲\n我住台南\n>>> 引用乙\n引用丙"

    with extract_override(spy):
        asyncio.run(memory.extract(user, next_guild_id(), said, None, said_at=nowtz()))

    [seen] = spy.seen
    assert "我住台南" in seen
    assert not any(q in seen for q in ("引用甲", "引用乙", "引用丙"))


# ── 改主意與順序 ──────────────────────────────────────────


def test_given_an_address_when_forgotten_then_renamed_only_the_latest_is_used(user):
    guild = next_guild_id()
    remember(user, guild, address=NICKNAME)

    assert remember(user, guild, forget_address=True) is True
    assert style_of(user, guild) is None

    remember(user, guild, address="阿明")
    rendered = style_of(user, guild)
    assert quoted("阿明") in rendered
    assert NICKNAME not in rendered


def test_given_a_newer_change_when_an_older_extraction_finishes_late_then_newer_stays(user):
    guild = next_guild_id()
    older, newer = later(-60), later(-30)
    remember(user, guild, said_at=newer, address="新稱呼")

    remember(user, guild, said_at=older, address="舊稱呼", tone="gentle")

    rendered = style_of(user, guild)
    assert quoted("新稱呼") in rendered
    assert "舊稱呼" not in rendered
    assert "溫柔" in rendered, "各欄位分開比時間"

    remember(user, guild, forget_address=True)
    remember(user, guild, said_at=newer, address="新稱呼")
    assert "新稱呼" not in style_of(user, guild), "取消之後，更早的訊息不能把它救回來"


def test_given_two_messages_when_handled_in_reverse_order_then_the_later_message_wins(bot, model, scene, persona_file):
    older, _ = trigger(bot, scene, "叫我舊的")
    newer, _ = trigger(bot, scene, "叫我新的")

    for message, address in ((newer, "新稱呼"), (older, "舊稱呼")):
        with extraction(address=address):
            handle(bot, message)

    rendered = style_of(scene.member.id, scene.guild.id)
    assert quoted("新稱呼") in rendered
    assert "舊稱呼" not in rendered


def test_given_three_jokes_when_a_fourth_arrives_and_one_is_forgotten_then_the_right_ones_remain(user):
    guild = next_guild_id()
    for name in ("梗一", "梗二", "梗三", "梗四"):
        remember(user, guild, add_jokes=[name])
    rendered = style_of(user, guild)
    assert "梗一" not in rendered
    assert all(quoted(n) in rendered for n in ("梗二", "梗三", "梗四"))

    remember(user, guild, forget_jokes=[1])

    rendered = style_of(user, guild)
    assert "梗二" not in rendered
    assert all(quoted(n) in rendered for n in ("梗三", "梗四"))


# ── /memory off 與提示 ────────────────────────────────────


def test_given_memory_off_when_extracting_then_nothing_is_written_or_applied_until_on(user):
    guild = next_guild_id()
    remember(user, guild, address=NICKNAME)
    set_disabled(user, True)
    calls: list[int] = []

    def respond(messages, info: AgentInfo) -> ModelResponse:
        calls.append(1)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"address": "阿明"})])

    with memory.extract_agent.override(model=FunctionModel(respond)):
        written = asyncio.run(memory.extract(user, guild, "叫我阿明", None, said_at=nowtz()))

    assert written is False
    assert calls == []
    assert style_of(user, guild) is None
    set_disabled(user, False)
    assert quoted(NICKNAME) in style_of(user, guild)


def test_given_memory_turned_off_while_extracting_then_the_result_is_discarded(user):
    guild = next_guild_id()

    def turn_off(messages, info: AgentInfo) -> ModelResponse:
        set_disabled(user, True)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"address": NICKNAME})])

    with memory.extract_agent.override(model=FunctionModel(turn_off)):
        written = asyncio.run(memory.extract(user, guild, "叫我大王", None, said_at=nowtz()))

    assert written is False
    set_disabled(user, False)
    assert style_of(user, guild) is None


def test_given_first_memory_is_only_a_style_then_the_reply_gets_the_memory_hint(
    bot, model, scene, real_notices, persona_file
):
    real_notices.append(scene.member.id)
    msg, sent = trigger(bot, scene, "以後這樣叫我")

    with extraction(address=NICKNAME):
        handle(bot, msg)

    reply = reply_text(msg)
    assert call_text(msg.reply.await_args) == reply
    assert edited_texts(sent) == [f"{reply}\n-# {MEMORY_HINT}"]
