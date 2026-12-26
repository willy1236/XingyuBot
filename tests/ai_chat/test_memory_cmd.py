"""A-15：`/memory view|delete|clear|off|on`（`starDiscord/cmds/memory.py` 的 cog `Memory`）。

指令以名稱從指令群組取得後直接呼叫 callback；`delete` 的參數名稱是 `memory`，值取自它自己的 autocomplete。
記憶與偏好走真的測試資料庫。

不能自動測：中文用戶端實際顯示中文指令名稱、DM 裡 Discord 是否列出指令（只驗 `contexts` 與 localization）。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy import text

from starlib import sqldb as real_sqldb
from starlib.utils import nowtz
from tests.ai_chat.fakes import (
    call_rendered_text,
    delete_rows_if_table,
    make_bot,
    make_interaction,
    next_guild_id,
    next_id,
    quoted,
    remember,
    style_of,
)

RETENTION_NOTE = "對話紀錄保留 30 天，供管理用途"

pytestmark = pytest.mark.usefixtures("real_memory")


def memory_cog():
    return importlib.import_module("starDiscord.cmds.memory").Memory


def group():
    [found] = [v for v in vars(memory_cog()).values() if isinstance(v, discord.SlashCommandGroup)]
    return found


def command(name: str):
    [found] = [c for c in group().subcommands if c.name == name]
    return found


def memory_call(name: str, *args):
    from starlib.ai_chat import memory

    try:
        return getattr(memory, name)(*args)
    finally:
        real_sqldb.release_session()


def add_memory(user_id: int, guild_id: int, content: str) -> None:
    with real_sqldb.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ai_chat.ai_memory (user_id, content, source_guild_id, created_at) "
                "VALUES (:u, :c, :g, now())"
            ),
            {"u": user_id, "c": content, "g": guild_id},
        )


def contents(user_id: int) -> set[str]:
    with real_sqldb.engine.connect() as conn:
        rows = conn.execute(text("SELECT content FROM ai_chat.ai_memory WHERE user_id = :u"), {"u": user_id})
        return {r.content for r in rows}


@pytest.fixture
def new_user(real_memory):
    users: list[int] = []

    def _new() -> int:
        user_id = next_id()
        users.append(user_id)
        real_memory.append(user_id)
        return user_id

    yield _new
    if users:
        delete_rows_if_table(real_sqldb.engine, "ai_chat.ai_memory_pref", "user_id = ANY(:ids)", {"ids": users})


@pytest.fixture
def user(new_user) -> int:
    return new_user()


@pytest.fixture
def bot():
    b = make_bot()
    guilds = {}

    def add_guild(name: str) -> int:
        g = MagicMock(spec=discord.Guild)
        g.id = next_guild_id()
        g.name = name
        guilds[g.id] = g
        return g.id

    b.get_guild = MagicMock(side_effect=guilds.get)
    b.add_guild = add_guild
    return b


def make_ctx(bot, user_id: int, *, guild_id: int | None = None) -> MagicMock:
    """`guild_id` 為 None 代表在 DM 使用。"""
    author = MagicMock(spec=discord.User)
    author.id = user_id
    ctx = MagicMock(spec=discord.ApplicationContext)
    ctx.bot = bot
    ctx.author = ctx.user = author
    ctx.guild_id = guild_id
    ctx.guild = None
    if guild_id is not None:
        ctx.guild = MagicMock(spec=discord.Guild)
        ctx.guild.id = guild_id
    ctx.respond = AsyncMock()
    ctx.defer = AsyncMock()
    ctx.send = AsyncMock()
    ctx.send_followup = AsyncMock()
    ctx.followup = MagicMock()
    ctx.followup.send = AsyncMock()
    return ctx


def run(bot, name: str, ctx, *args):
    cog = memory_cog()(bot)

    async def go():
        await asyncio.wait_for(command(name).callback(cog, ctx, *args), 10)

    asyncio.run(go())


def sends(ctx) -> list:
    """使用者看得到的每次送出；全部都要是 ephemeral。"""
    assert ctx.send.await_count == 0, "不能用公開訊息回應"
    calls = [*ctx.respond.await_args_list, *ctx.followup.send.await_args_list, *ctx.send_followup.await_args_list]
    for c in calls:
        assert c.kwargs.get("ephemeral") is True, c
    return calls


def shown(ctx) -> str:
    return "\n".join(call_rendered_text(c) for c in sends(ctx))


def autocomplete(bot, user_id: int, typed: str = "") -> list:
    cog = memory_cog()(bot)
    [option] = [o for o in command("delete").options if o.name == "memory"]
    callback = option.autocomplete
    assert callback is not None, "delete 的 memory 參數要有 autocomplete"
    actx = MagicMock(spec=discord.AutocompleteContext)
    actx.interaction = MagicMock()
    actx.interaction.user.id = user_id
    actx.value = typed
    actx.options = {}
    actx.bot = bot
    actx.cog = cog

    async def go():
        # 比照 py-cord 的呼叫方式：兩個參數的 callback 是 cog method
        takes_self = len(inspect.signature(callback).parameters) == 2
        result = callback(cog, actx) if takes_self else callback(actx)
        return await result if inspect.isawaitable(result) else result

    return list(asyncio.run(go()))


# ── view ──────────────────────────────────────────────────


def test_view_lists_contents_sources_and_retention_note(bot, user, new_user):
    first, second = bot.add_guild("貓咪研究所"), bot.add_guild("台南同好會")
    add_memory(user, first, "我喜歡貓")
    add_memory(user, second, "我住台南")
    add_memory(new_user(), first, "別人的秘密")
    ctx = make_ctx(bot, user)

    run(bot, "view", ctx)

    out = shown(ctx)
    for expected in ("我喜歡貓", "貓咪研究所", "我住台南", "台南同好會", RETENTION_NOTE):
        assert expected in out
    assert "別人的秘密" not in out


def test_view_splits_long_list_into_embeds_within_discord_limits(bot, user):
    guild = bot.add_guild("貓咪研究所")
    facts = [f"第{i:03d}件事" + "長" * 190 for i in range(100)]
    for fact in facts:
        add_memory(user, guild, fact)
    ctx = make_ctx(bot, user)

    run(bot, "view", ctx)

    out, embeds = shown(ctx), []
    for c in sends(ctx):
        batch = list(c.kwargs.get("embeds") or [])
        if c.kwargs.get("embed") is not None:
            batch.append(c.kwargs["embed"])
        assert len(batch) <= 10
        assert sum(len(e) for e in batch) <= 6000, "一則訊息的 embed 合計上限"
        embeds.extend(batch)
    assert len(embeds) > 1
    assert all(len(e.description or "") <= 4096 and len(e.fields) <= 25 for e in embeds)
    assert [f[:6] for f in facts if f[:6] not in out] == []


# ── delete ────────────────────────────────────────────────


def test_autocomplete_lists_only_own_memories(bot, user, new_user):
    guild = next_guild_id()
    add_memory(user, guild, "我喜歡貓")
    add_memory(user, guild, "我住台南")
    add_memory(new_user(), guild, "別人的秘密")

    choices = autocomplete(bot, user)

    assert sorted(c.name for c in choices) == sorted(["我喜歡貓", "我住台南"])


def test_delete_selected_memory(bot, user):
    guild = next_guild_id()
    add_memory(user, guild, "留下")
    add_memory(user, guild, "刪掉")
    [choice] = [c for c in autocomplete(bot, user) if c.name == "刪掉"]
    ctx = make_ctx(bot, user)

    run(bot, "delete", ctx, choice.value)

    assert contents(user) == {"留下"}
    assert sends(ctx)


def test_delete_others_memory_is_refused(bot, user, new_user):
    other = new_user()
    add_memory(other, next_guild_id(), "別人的秘密")
    [choice] = autocomplete(bot, other)
    ctx = make_ctx(bot, user)

    run(bot, "delete", ctx, choice.value)

    assert contents(other) == {"別人的秘密"}
    assert sends(ctx)


# ── clear ─────────────────────────────────────────────────


def run_clear(bot, ctx, *, button: int, has_data=None) -> list:
    """`button` 0 是確認、1 是取消；回傳出現過的 `ConfirmView`。"""
    from starDiscord.uiElement.view import ConfirmView

    views, tasks = [], []

    async def press(view):
        message = MagicMock(spec=discord.Message)
        interaction = make_interaction(ctx.author, message)
        if await view.interaction_check(interaction):
            await view.children[button].callback(interaction)

    async def capture(*args, **kwargs):
        view = kwargs.get("view")
        if view is not None and not views:
            assert isinstance(view, ConfirmView)
            assert (has_data or (lambda: contents(ctx.author.id)))(), "確認前不能先刪"
            views.append(view)
            tasks.append(asyncio.get_running_loop().create_task(press(view)))
        return MagicMock()

    ctx.respond.side_effect = capture
    cog = memory_cog()(bot)

    async def go():
        await asyncio.wait_for(command("clear").callback(cog, ctx), 10)
        await asyncio.gather(*tasks)

    asyncio.run(go())
    return views


@pytest.mark.parametrize(("button", "left"), [(0, set()), (1, {"我喜歡貓", "我住台南"})], ids=["confirm", "cancel"])
def test_clear_needs_confirmation(bot, user, new_user, button, left):
    other = new_user()
    guild = next_guild_id()
    add_memory(user, guild, "我喜歡貓")
    add_memory(user, guild, "我住台南")
    add_memory(other, guild, "別人的秘密")
    ctx = make_ctx(bot, user)

    views = run_clear(bot, ctx, button=button)

    assert len(views) == 1
    assert contents(user) == left
    assert contents(other) == {"別人的秘密"}
    sends(ctx)


# ── A-25：相處方式 ────────────────────────────────────────

NICKNAME = "阿哲大王"
JOKE = "貓是老闆"


def choice_of(bot, user_id: int, text_: str):
    [choice] = [c for c in autocomplete(bot, user_id) if text_ in c.name]
    return choice


def test_view_lists_styles_with_sources_even_without_facts(bot, user, new_user):
    first, second = bot.add_guild("貓咪研究所"), bot.add_guild("台南同好會")
    remember(user, first, address=NICKNAME, add_jokes=[JOKE])
    remember(user, second, tone="gentle")
    remember(new_user(), first, address="別人的稱呼")
    ctx = make_ctx(bot, user)

    run(bot, "view", ctx)

    out = shown(ctx)
    for expected in (NICKNAME, JOKE, "溫柔", "貓咪研究所", "台南同好會"):
        assert expected in out
    assert "別人的稱呼" not in out
    assert "目前沒有記憶" not in out


def test_delete_removes_only_the_selected_style_item(bot, user):
    guild = bot.add_guild("貓咪研究所")
    add_memory(user, guild, "我喜歡貓")
    remember(user, guild, address=NICKNAME, tone="gentle", add_jokes=[JOKE, "週五吃拉麵"])
    names = [c.name for c in autocomplete(bot, user)]
    assert "我喜歡貓" in names[-1], "相處方式排在事實記憶前面"

    run(bot, "delete", make_ctx(bot, user), choice_of(bot, user, JOKE).value)

    rendered = style_of(user, guild)
    assert JOKE not in rendered
    assert all(x in rendered for x in (quoted(NICKNAME), quoted("週五吃拉麵"), "溫柔"))

    run(bot, "delete", make_ctx(bot, user), choice_of(bot, user, NICKNAME).value)
    run(bot, "delete", make_ctx(bot, user), choice_of(bot, user, "溫柔").value)

    rendered = style_of(user, guild)
    assert NICKNAME not in rendered and "溫柔" not in rendered
    assert quoted("週五吃拉麵") in rendered
    assert contents(user) == {"我喜歡貓"}


def test_deleted_style_is_not_written_back_by_an_older_extraction(bot, user):
    guild = bot.add_guild("貓咪研究所")
    said_before_delete = nowtz() - timedelta(seconds=30)
    remember(user, guild, said_at=said_before_delete - timedelta(seconds=30), address=NICKNAME, add_jokes=[JOKE])
    for item in (NICKNAME, JOKE):
        run(bot, "delete", make_ctx(bot, user), choice_of(bot, user, item).value)

    remember(user, guild, said_at=said_before_delete, address=NICKNAME, add_jokes=[JOKE])

    assert style_of(user, guild) is None
    remember(user, guild, address="阿明")
    assert quoted("阿明") in style_of(user, guild)


def test_others_and_hand_typed_style_values_are_not_found(bot, user, new_user):
    guild = bot.add_guild("貓咪研究所")
    other = new_user()
    remember(other, guild, address=NICKNAME, add_jokes=[JOKE])
    remember(user, guild, tone="serious")
    values = [choice_of(bot, other, NICKNAME).value, choice_of(bot, other, JOKE).value]
    values += ["s:abc:address", f"s:{guild}:nope", f"s:{'9' * 30}:address", f"s:{guild}:joke:zzzz"]

    for value in values:
        ctx = make_ctx(bot, user)
        run(bot, "delete", ctx, value)
        assert "找不到這條記憶" in shown(ctx), value

    theirs = style_of(other, guild)
    assert quoted(NICKNAME) in theirs and quoted(JOKE) in theirs
    assert "正經" in style_of(user, guild)


@pytest.mark.parametrize(("button", "kept"), [(0, False), (1, True)], ids=["confirm", "cancel"])
def test_clear_covers_a_member_who_only_has_styles(bot, user, button, kept):
    first, second = bot.add_guild("貓咪研究所"), bot.add_guild("台南同好會")
    said_before_clear = nowtz()
    remember(user, first, said_at=said_before_clear - timedelta(seconds=30), address=NICKNAME)
    remember(user, second, add_jokes=[JOKE])

    views = run_clear(bot, make_ctx(bot, user), button=button, has_data=lambda: style_of(user, first))

    assert len(views) == 1
    remember(user, first, said_at=said_before_clear, address=NICKNAME)
    assert (style_of(user, first) is not None) is kept
    assert (style_of(user, second) is not None) is kept


def test_styles_can_be_viewed_and_deleted_while_memory_is_off_in_dm(bot, user):
    guild = bot.add_guild("貓咪研究所")
    remember(user, guild, address=NICKNAME)
    run(bot, "off", make_ctx(bot, user))
    ctx = make_ctx(bot, user)

    run(bot, "view", ctx)
    assert NICKNAME in shown(ctx)
    run(bot, "delete", make_ctx(bot, user), choice_of(bot, user, NICKNAME).value)

    run(bot, "on", make_ctx(bot, user))
    assert style_of(user, guild) is None


# ── off / on ──────────────────────────────────────────────


def test_off_then_on(bot, user):
    add_memory(user, next_guild_id(), "我喜歡貓")
    ctx = make_ctx(bot, user)

    run(bot, "off", ctx)

    assert memory_call("is_disabled", user) is True
    assert contents(user) == {"我喜歡貓"}
    assert sends(ctx)

    ctx = make_ctx(bot, user)
    run(bot, "on", ctx)

    assert memory_call("is_disabled", user) is False
    assert sends(ctx)


# ── 誰在哪裡都能用 ────────────────────────────────────────


@pytest.mark.parametrize("where", ["blocked"])
def test_usable_anywhere(bot, user, block_user, where):
    guild_id = None
    if where != "dm":
        guild_id = next_guild_id()
    if where == "blocked":
        block_user(user)
    add_memory(user, next_guild_id(), "我喜歡貓")

    ctx = make_ctx(bot, user, guild_id=guild_id)
    run(bot, "view", ctx)
    assert "我喜歡貓" in shown(ctx)

    run(bot, "off", make_ctx(bot, user, guild_id=guild_id))
    assert memory_call("is_disabled", user) is True
    run(bot, "on", make_ctx(bot, user, guild_id=guild_id))

    [choice] = autocomplete(bot, user)
    run(bot, "delete", make_ctx(bot, user, guild_id=guild_id), choice.value)
    assert contents(user) == set()


# ── 指令樹 ────────────────────────────────────────────────
