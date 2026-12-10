"""A-05：`/ai persona view|set|clear` 的檢查順序、ephemeral 回應與 localization（真的測試資料庫）。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib.ai_chat import persona
from starlib.fileDatabase import Jsondb
from tests.ai_chat.fakes import make_bot, make_guild, make_member

# conftest 預設把 persona.get_supplement 換成 no-op；這裡要測真的補充說明讀寫
pytestmark = pytest.mark.usefixtures("real_persona")


@pytest.fixture
def cog():
    from starDiscord.cmds.ai_chat import AIChat

    return AIChat(make_bot())


@pytest.fixture
def guild():
    g = make_guild(make_bot())
    yield g
    persona.set_supplement(g.id, None)


def make_ctx(guild, *, manage_guild: bool) -> MagicMock:
    ctx = MagicMock(spec=discord.ApplicationContext)
    ctx.guild = guild
    ctx.guild_id = guild.id
    author = make_member(guild)
    author.guild_permissions = discord.Permissions(manage_guild=manage_guild)
    ctx.author = author
    ctx.respond = AsyncMock()
    return ctx


def run(cog, name: str, ctx, *args):
    command = getattr(type(cog), name)
    asyncio.run(command.callback(cog, ctx, *args))


def responses(ctx) -> list[str]:
    for call in ctx.respond.await_args_list:
        assert call.kwargs.get("ephemeral") is True, call
    return [call.args[0] for call in ctx.respond.await_args_list]


@pytest.fixture
def opened(guild, enable_ai):
    enable_ai(guild.id)
    return guild


class TestPersonaCommands:
    def test_set_view_clear(self, cog, opened):
        ctx = make_ctx(opened, manage_guild=True)
        run(cog, "view", ctx)
        run(cog, "set", ctx, "  這裡的成員都叫旅人 ")
        run(cog, "view", ctx)
        assert persona.get_supplement(opened.id) == "這裡的成員都叫旅人"
        run(cog, "clear", ctx)
        run(cog, "view", ctx)
        out = responses(ctx)
        assert out[0] == "本伺服器還沒有設定補充說明"
        assert "這裡的成員都叫旅人" in out[1]
        assert "這裡的成員都叫旅人" in out[2]
        assert "已清除" in out[3]
        assert out[4] == "本伺服器還沒有設定補充說明"
        assert persona.get_supplement(opened.id) is None

    def test_too_long_rejected_and_unchanged(self, cog, opened):
        ctx = make_ctx(opened, manage_guild=True)
        persona.set_supplement(opened.id, "原本的")
        run(cog, "set", ctx, "字" * 501)
        assert responses(ctx) == ["補充說明不能超過 500 字"]
        assert persona.get_supplement(opened.id) == "原本的"

    def test_blank_rejected_and_unchanged(self, cog, opened):
        ctx = make_ctx(opened, manage_guild=True)
        persona.set_supplement(opened.id, "原本的")
        run(cog, "set", ctx, "   ")
        assert responses(ctx) == ["補充說明不能是空的，要清除請用 /ai persona clear"]
        assert persona.get_supplement(opened.id) == "原本的"

    @pytest.mark.parametrize(("name", "args"), [("view", ()), ("set", ("新的",)), ("clear", ())])
    def test_no_manage_guild(self, cog, opened, name, args):
        persona.set_supplement(opened.id, "原本的")
        ctx = make_ctx(opened, manage_guild=False)
        run(cog, name, ctx, *args)
        assert responses(ctx) == ["權限不足：需要伺服器的「管理伺服器」權限"]
        assert persona.get_supplement(opened.id) == "原本的"

    @pytest.mark.parametrize("manage_guild", [True, False])
    @pytest.mark.parametrize(("name", "args"), [("view", ()), ("set", ("新的",)), ("clear", ())])
    def test_not_enabled_checked_first(self, cog, guild, name, args, manage_guild):
        ctx = make_ctx(guild, manage_guild=manage_guild)
        run(cog, name, ctx, *args)
        assert responses(ctx) == ["本伺服器未開放 AI"]
        assert persona.get_supplement(guild.id) is None


class TestCommandTree:
    def test_names_and_localizations(self):
        from starDiscord.cmds.ai_chat import AIChat

        names = Jsondb.cmd_names
        group = AIChat.ai_cmd
        assert group.name == "ai"
        assert group.name_localizations == names["ai"]
        assert group.contexts == {discord.InteractionContextType.guild}
        [sub] = group.subcommands
        assert sub.name == "persona"
        assert sub.name_localizations == names["ai_persona"]
        assert {c.name: c.name_localizations for c in sub.subcommands} == {
            "view": names["ai_persona_view"],
            "set": names["ai_persona_set"],
            "clear": names["ai_persona_clear"],
        }
        for key in ("ai", "ai_persona", "ai_persona_view", "ai_persona_set", "ai_persona_clear"):
            assert names[key]["zh-TW"]
