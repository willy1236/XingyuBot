"""A-05：伺服器的人格補充說明——`starlib.ai_chat.persona` 的驗證、讀寫、prompt 組合，與 `/ai persona view|set|clear`。

補充說明的 DB 走 `persona` 模組的 `sqldb`，換成 `repo`（外層交易，測完 rollback）；伺服器開關沿用 A-02 的 `enable_ai`。
persona.md 用 tmp_path 的假檔，不依賴本機有它。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.ai_chat.fakes import next_guild_id

ROOT = Path(__file__).resolve().parents[2]
PERSONA = "# 星羽\n\n測試用的角色設定。\n"
TOO_LONG = "字" * 501
NOT_ENABLED = "本伺服器未開放 AI"


@pytest.fixture
def persona_file(tmp_path, monkeypatch):
    from starlib.ai_chat import persona

    path = tmp_path / "persona.md"
    path.write_text(PERSONA, encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield path
    persona._persona.cache_clear()


@pytest.fixture
def persona_db(repo, monkeypatch, real_persona):
    from starlib.ai_chat import persona

    monkeypatch.setattr(persona, "sqldb", repo, raising=False)
    return repo


# ── 驗證 ──────────────────────────────────────────────────


class TestValidate:
    def test_501_chars_is_rejected_with_reason(self):
        from starlib.ai_chat import persona

        assert persona.validate_supplement(TOO_LONG) == "補充說明不能超過 500 字"


# ── 讀寫 ──────────────────────────────────────────────────


class TestStore:
    def test_guilds_are_separate(self, persona_db):
        from starlib.ai_chat import persona

        first, second = next_guild_id(), next_guild_id()
        persona.set_supplement(first, "只屬於第一個")

        assert persona.get_supplement(second) is None

    def test_set_if_stale_original_is_rejected(self, persona_db):
        from starlib.ai_chat import persona

        guild_id = next_guild_id()
        persona.set_supplement(guild_id, "現在的")

        assert persona.set_supplement_if(guild_id, "打開表單時的", "新的") == 0
        assert persona.get_supplement(guild_id) == "現在的"


# ── prompt 組合 ───────────────────────────────────────────


class TestSystemPrompt:
    def test_supplement_only_in_its_guild(self, persona_file, persona_db):
        from starlib.ai_chat import persona, prompt

        guild_id = next_guild_id()
        persona.set_supplement(guild_id, "只屬於這裡")
        other = persona.get_supplement(next_guild_id())

        assert "只屬於這裡" not in prompt.persona_block(persona.shared_persona(), other)


# ── /ai persona ───────────────────────────────────────────


def ai_group():
    from starDiscord.cmds.ai_chat import AIChat

    group = AIChat.ai_cmd
    assert isinstance(group, discord.SlashCommandGroup)
    return group


def find_sub(group, name: str):
    found = [c for c in group.subcommands if c.name == name]
    assert len(found) == 1, f"{group.name} 底下沒有 {name}：{[c.name for c in group.subcommands]}"
    return found[0]


def persona_command(name: str):
    return find_sub(find_sub(ai_group(), "persona"), name)


def make_ctx(guild_id: int, *, manage_guild: bool) -> MagicMock:
    ctx = MagicMock()
    ctx.guild = MagicMock(spec=discord.Guild)
    ctx.guild.id = guild_id
    ctx.guild_id = guild_id
    ctx.author = MagicMock(spec=discord.Member)
    ctx.author.id = 9190000000000017
    perms = discord.Permissions.none()
    perms.manage_guild = manage_guild
    ctx.author.guild_permissions = perms
    ctx.respond = AsyncMock()
    ctx.defer = AsyncMock()
    ctx.followup = MagicMock()
    ctx.followup.send = AsyncMock()
    return ctx


def run_command(name: str, ctx, **kwargs) -> None:
    from starDiscord.cmds.ai_chat import AIChat

    bot = MagicMock()
    cog = AIChat(bot)
    asyncio.run(persona_command(name).callback(cog, ctx, **kwargs))


def response_text(ctx) -> str:
    ctx.respond.assert_awaited_once()
    call = ctx.respond.await_args
    parts = [str(a) for a in call.args if isinstance(a, str)]
    if isinstance(call.kwargs.get("content"), str):
        parts.append(call.kwargs["content"])
    embeds = list(call.kwargs.get("embeds") or [])
    if call.kwargs.get("embed") is not None:
        embeds.append(call.kwargs["embed"])
    for e in embeds:
        parts.extend(str(x) for x in (e.title, e.description) if x)
        parts.extend(f"{f.name}\n{f.value}" for f in e.fields)
    return "\n".join(parts)


def assert_ephemeral(ctx) -> None:
    ctx.respond.assert_awaited_once()
    assert ctx.respond.await_args.kwargs.get("ephemeral") is True, ctx.respond.await_args


ALL = [("view", {}), ("set", {"text": "新的說明"}), ("clear", {})]


class TestCommand:
    @pytest.mark.parametrize(("name", "kwargs"), ALL[1:2], ids=["set"])
    def test_not_enabled_guild_comes_before_permission(self, persona_db, name, kwargs):
        from starlib.ai_chat import persona

        guild_id = next_guild_id()
        ctx = make_ctx(guild_id, manage_guild=False)

        run_command(name, ctx, **kwargs)

        assert NOT_ENABLED in response_text(ctx)
        assert_ephemeral(ctx)
        assert persona.get_supplement(guild_id) is None

    @pytest.mark.parametrize(("name", "kwargs"), ALL, ids=[n for n, _ in ALL])
    def test_without_manage_guild_is_denied(self, persona_db, enable_ai, name, kwargs):
        from starlib.ai_chat import persona

        guild_id = next_guild_id()
        enable_ai(guild_id)
        persona.set_supplement(guild_id, "原本的")
        ctx = make_ctx(guild_id, manage_guild=False)

        run_command(name, ctx, **kwargs)

        text = response_text(ctx)
        assert "權限" in text
        assert NOT_ENABLED not in text
        assert "原本的" not in text
        assert_ephemeral(ctx)
        assert persona.get_supplement(guild_id) == "原本的"

    def test_set_then_view_then_clear(self, persona_db, enable_ai):
        from starlib.ai_chat import persona

        guild_id = next_guild_id()
        enable_ai(guild_id)

        ctx = make_ctx(guild_id, manage_guild=True)
        run_command("set", ctx, text="大家叫版主「老大」")
        assert_ephemeral(ctx)
        assert persona.get_supplement(guild_id) == "大家叫版主「老大」"

        ctx = make_ctx(guild_id, manage_guild=True)
        run_command("view", ctx)
        assert "大家叫版主「老大」" in response_text(ctx)
        assert_ephemeral(ctx)

        ctx = make_ctx(guild_id, manage_guild=True)
        run_command("clear", ctx)
        assert_ephemeral(ctx)
        assert persona.get_supplement(guild_id) is None

        ctx = make_ctx(guild_id, manage_guild=True)
        run_command("view", ctx)
        assert "大家叫版主「老大」" not in response_text(ctx)
        assert_ephemeral(ctx)


# ── 指令名稱 ──────────────────────────────────────────────
