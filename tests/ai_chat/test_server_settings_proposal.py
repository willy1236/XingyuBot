"""A-14：用對話修改語音時數統計與自動禁言——`tools/server_settings.py` 的 `propose_server_settings` 與 `ServerSettingChange`。

約定：每個非 None 的欄位一項，`key="server_setting:<欄位名>"`、`permission="manage_guild"`；與目前值相同的欄位不加入。

不能自動測（模型行為，要用真 Gemini 手動驗）：資訊不足時先反問、沒有權限時向發話者說明需要的權限。
後台與 `/server setting` 看到相同結果：由同一份資料表與快取保證，`setting_changes/test_save_server_settings.py` 驗寫入。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy import delete

from starlib import sqldb
from starlib.auto_timeout import moderate_members_issue
from starlib.database import GuildSetting
from starlib.database.postgresql.cache import ListCache
from tests.ai_chat.fakes import (
    embed_text,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
)

FIELDS = ("voice_time_counter", "auto_timeout_enabled", "auto_timeout_times", "auto_timeout_seconds")


def key(field: str) -> str:
    return f"server_setting:{field}"


@pytest.fixture
def scene(monkeypatch):
    counters = ListCache()
    counters.load([])
    monkeypatch.setattr(sqldb.cache, "voice_time_counter", counters)

    bot = make_bot()
    guild = make_guild(bot)
    guild.me.guild_permissions = discord.Permissions.all()
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_guild=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, "改設定", mentions=[bot.user])
    yield SimpleNamespace(bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger)
    sqldb.release_session()
    table = GuildSetting.__table__  # pyright: ignore[reportAttributeAccessIssue]
    with sqldb.engine.begin() as conn:
        conn.execute(delete(table).where(table.c.guild_id == guild.id))


def make_ctx(scene):
    from starDiscord.ai_chat.deps import ChatDeps

    deps = ChatDeps(
        bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
    )
    return SimpleNamespace(deps=deps)


def the_tool():
    from starDiscord.ai_chat.tools import server_settings as module

    [tool] = [t for t in module.TOOLS if t.name == "propose_server_settings"]
    return tool


def call(ctx, **fields) -> str:
    args = dict.fromkeys(FIELDS) | fields

    async def run():
        result = the_tool().function(ctx, **args)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(run())


def items(ctx) -> dict:
    return {i.key: i for i in ctx.deps.proposal}


def seed(scene, **columns) -> None:
    sqldb.upsert_guild_setting(scene.guild.id, columns)
    sqldb.release_session()


def stored(scene) -> dict:
    from starDiscord.setting_changes import server_settings

    try:
        return server_settings.current(scene.guild.id)
    finally:
        sqldb.release_session()


def confirm(scene, ctx) -> str:
    """按下「確認」，回傳結果 embed 的文字。"""
    from starDiscord.ai_chat.proposal import ProposalView

    message = MagicMock(spec=discord.Message)
    message.id = next_id()
    message.edit = AsyncMock()

    async def run():
        view = ProposalView(bot=scene.bot, user_id=scene.speaker.id, guild=scene.guild, items=list(ctx.deps.proposal))
        view.message = message
        [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
        await button.callback(make_interaction(scene.speaker, message))

    asyncio.run(run())
    return embed_text(message.edit.await_args.kwargs["embed"])


ALL_CHANGES = {
    "voice_time_counter": True,
    "auto_timeout_enabled": True,
    "auto_timeout_times": 5,
    "auto_timeout_seconds": 3600,
}


class TestPropose:
    def test_schema(self):
        props = the_tool().tool_def.parameters_json_schema["properties"]
        expected = dict(zip(FIELDS, ["boolean", "boolean", "integer", "integer"], strict=True))
        for name, kind in expected.items():
            types = {t.get("type") for t in props[name].get("anyOf", [props[name]])}
            assert types == {kind, "null"}, (name, props[name])

    def test_one_item_per_field_and_confirm_applies(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, **ALL_CHANGES)

        assert "已加入提案" in reply
        assert set(items(ctx)) == {key(f) for f in FIELDS}
        for item in ctx.deps.proposal:
            assert item.permission == "manage_guild"
            assert item.before and item.after and item.before != item.after
        times = items(ctx)[key("auto_timeout_times")]
        assert "3" in times.before and "5" in times.after

        shown = confirm(scene, ctx)

        assert "❌" not in shown
        assert stored(scene) == ALL_CHANGES

    def test_only_given_fields(self, scene):
        ctx = make_ctx(scene)

        call(ctx, voice_time_counter=True)

        assert set(items(ctx)) == {key("voice_time_counter")}

    def test_false_is_a_change(self, scene):
        seed(scene, voice_time_counter=True)
        ctx = make_ctx(scene)

        call(ctx, voice_time_counter=False)

        assert set(items(ctx)) == {key("voice_time_counter")}

    def test_all_none_adds_nothing(self, scene):
        ctx = make_ctx(scene)

        assert call(ctx)
        assert ctx.deps.proposal == []

    def test_same_as_current_is_not_added(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, auto_timeout_times=3, voice_time_counter=False)

        assert reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize(
        ("field", "value", "hints"),
        [
            ("auto_timeout_times", 0, ("1", "20")),
            ("auto_timeout_times", 21, ("1", "20")),
            ("auto_timeout_seconds", 90, ("整分鐘", "7 天")),
            ("auto_timeout_seconds", 7 * 86400 + 60, ("整分鐘", "7 天")),
        ],
    )
    def test_out_of_range_explains_and_is_not_added(self, scene, field, value, hints):
        ctx = make_ctx(scene)

        reply = call(ctx, **{field: value})

        assert all(h in reply for h in hints), reply
        assert ctx.deps.proposal == []

    def test_without_manage_server(self, scene):
        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True)
        ctx = make_ctx(scene)

        reply = call(ctx, voice_time_counter=True)

        assert "Manage Server" in reply
        assert ctx.deps.proposal == []

    def test_enabling_auto_timeout_without_moderate_members_adds_note(self, scene):
        scene.guild.me.guild_permissions = discord.Permissions.none()
        consequence = moderate_members_issue(scene.guild).consequence
        ctx = make_ctx(scene)

        call(ctx, auto_timeout_enabled=True, voice_time_counter=True)

        assert consequence in "\n".join(items(ctx)[key("auto_timeout_enabled")].notes)
        assert items(ctx)[key("voice_time_counter")].notes == ()
        assert "❌" not in confirm(scene, ctx), "提醒不擋套用"

    def test_no_note_with_moderate_members(self, scene):
        ctx = make_ctx(scene)

        call(ctx, auto_timeout_enabled=True)

        assert items(ctx)[key("auto_timeout_enabled")].notes == ()

    def test_no_note_when_disabling(self, scene):
        seed(scene, auto_timeout_enabled=True)
        scene.guild.me.guild_permissions = discord.Permissions.none()
        ctx = make_ctx(scene)

        call(ctx, auto_timeout_enabled=False)

        assert items(ctx)[key("auto_timeout_enabled")].notes == ()


class TestConfirm:
    def test_conflict_only_affects_that_field(self, scene):
        ctx = make_ctx(scene)
        call(ctx, auto_timeout_times=5, voice_time_counter=True)
        seed(scene, timeout_after_warning_times=17)

        shown = confirm(scene, ctx)

        lines = shown.splitlines()
        assert any(line.startswith("❌") for line in lines) and any(line.startswith("✅") for line in lines)
        assert "設定已被變更" in shown and "17" in shown
        assert stored(scene)["auto_timeout_times"] == 17
        assert stored(scene)["voice_time_counter"] is True
