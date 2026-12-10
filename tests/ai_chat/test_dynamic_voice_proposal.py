"""A-13：用對話設定、移除動態語音大廳——`tools/dynamic_voice.py` 的 `propose_dynamic_voice` 與產生的變更項目。

約定：
- `channel_id`／`template` 為 None 表示沿用目前值；`template=""` 清除樣板；`delete=True` 移除大廳（忽略另外兩個參數）。
- 一個伺服器一項，`key="dynamic_voice"`、`permission="manage_channels"`；`before`／`after` 含頻道 mention 與樣板。

不能自動測（模型行為，要用真 Gemini 手動驗）：資訊不足時先反問、沒有權限時向發話者說明需要的權限。
後台與 `/channel voice` 看到相同結果：由同一份資料表與快取保證，`setting_changes/test_save_dynamic_voice.py` 驗寫入。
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
from starlib.database import DynamicVoiceLobby
from starlib.database.postgresql.cache import DictCache, ListCache
from starlib.dynamic_voice import lobby_permission_issues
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


def voice_channel(guild, name: str = "建立語音"):
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = next_id()
    ch.name = name
    ch.guild = guild
    ch.type = discord.ChannelType.voice
    ch.mention = f"<#{ch.id}>"
    ch.category = None
    ch.permissions_for = MagicMock(return_value=discord.Permissions.all())
    guild._channels[ch.id] = ch
    return ch


@pytest.fixture
def scene(monkeypatch):
    lobbies, rooms = DictCache(), ListCache()
    lobbies.load({})
    rooms.load([])
    monkeypatch.setattr(sqldb.cache, "dynamic_voice_lobby", lobbies)
    monkeypatch.setattr(sqldb.cache, "dynamic_voice_room", rooms)

    bot = make_bot()
    guild = make_guild(bot)
    guild.me.guild_permissions = discord.Permissions.all()
    text_channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_channels=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(text_channel, speaker, "設定動態語音", mentions=[bot.user])
    yield SimpleNamespace(
        bot=bot,
        guild=guild,
        channel=text_channel,
        speaker=speaker,
        trigger=trigger,
        lobby=voice_channel(guild),
        rooms=rooms,
    )
    sqldb.release_session()
    table = DynamicVoiceLobby.__table__  # pyright: ignore[reportAttributeAccessIssue]
    with sqldb.engine.begin() as conn:
        conn.execute(delete(table).where(table.c.guild_id == guild.id))


def make_ctx(scene):
    from starDiscord.ai_chat.deps import ChatDeps

    deps = ChatDeps(
        bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
    )
    return SimpleNamespace(deps=deps)


def the_tool():
    from starDiscord.ai_chat.tools import dynamic_voice as module

    [tool] = [t for t in module.TOOLS if t.name == "propose_dynamic_voice"]
    return tool


def call(ctx, *, channel_id: str | None = None, template: str | None = None, delete: bool = False) -> str:
    async def run():
        result = the_tool().function(ctx, channel_id=channel_id, template=template, delete=delete)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(run())


def item_of(ctx):
    [item] = ctx.deps.proposal
    return item


def seed(scene, channel, template: str | None = None) -> None:
    sqldb.add_dynamic_voice_lobby(scene.guild.id, channel.id, template)
    sqldb.release_session()


def stored(scene) -> tuple[int, str | None] | None:
    row = sqldb.get_dynamic_voice_lobby_fresh(scene.guild.id)
    result = None if row is None else (row.channel_id, row.default_room_name)
    sqldb.release_session()
    return result


class TestPropose:
    def test_schema(self):
        props = the_tool().tool_def.parameters_json_schema["properties"]
        for name in ("channel_id", "template"):
            types = {t.get("type") for t in props[name].get("anyOf", [props[name]])}
            assert types == {"string", "null"}, (name, props[name])
        assert props["delete"]["type"] == "boolean"

    def test_new_lobby(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, channel_id=str(scene.lobby.id), template="{member} 的房間")

        assert reply == "已加入提案，等待發話者確認"
        item = item_of(ctx)
        assert (item.key, item.permission) == ("dynamic_voice", "manage_channels")
        assert item.before is None
        assert scene.lobby.mention in item.after and "{member} 的房間" in item.after
        assert item.notes == ()
        assert stored(scene) is None, "確認前不寫入"

        asyncio.run(item.apply(scene.guild))

        assert stored(scene) == (scene.lobby.id, "{member} 的房間")

    def test_change_template_keeps_channel(self, scene):
        seed(scene, scene.lobby, "舊樣板")
        ctx = make_ctx(scene)

        call(ctx, template="新樣板")

        item = item_of(ctx)
        assert scene.lobby.mention in item.before and "舊樣板" in item.before
        assert scene.lobby.mention in item.after and "新樣板" in item.after
        asyncio.run(item.apply(scene.guild))
        assert stored(scene) == (scene.lobby.id, "新樣板")

    def test_change_channel_keeps_template(self, scene):
        other = voice_channel(scene.guild, "另一個大廳")
        seed(scene, scene.lobby, "樣板")
        ctx = make_ctx(scene)

        call(ctx, channel_id=str(other.id))

        item = item_of(ctx)
        assert other.mention in item.after
        asyncio.run(item.apply(scene.guild))
        assert stored(scene) == (other.id, "樣板")

    def test_empty_template_clears(self, scene):
        seed(scene, scene.lobby, "樣板")
        ctx = make_ctx(scene)

        call(ctx, template="")

        asyncio.run(item_of(ctx).apply(scene.guild))
        assert stored(scene) == (scene.lobby.id, None)

    def test_delete(self, scene):
        from starDiscord.ai_chat.proposal import proposal_embed

        seed(scene, scene.lobby, "樣板")
        ctx = make_ctx(scene)

        call(ctx, delete=True)

        item = item_of(ctx)
        assert item.after is None
        assert scene.lobby.mention in item.before
        assert "🗑" in embed_text(proposal_embed([item]))
        asyncio.run(item.apply(scene.guild))
        assert stored(scene) is None

    def test_delete_without_lobby_is_not_added(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, delete=True)

        assert reply
        assert ctx.deps.proposal == []

    def test_no_channel_and_no_lobby_is_not_added(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, template="樣板")

        assert reply
        assert ctx.deps.proposal == []

    def test_same_as_current_is_not_added(self, scene):
        seed(scene, scene.lobby, "樣板")
        ctx = make_ctx(scene)

        reply = call(ctx, channel_id=str(scene.lobby.id), template="樣板")

        assert reply
        assert ctx.deps.proposal == []

    def test_non_numeric_channel_id_is_not_added(self, scene):
        ctx = make_ctx(scene)

        reply = call(ctx, channel_id="建立語音")

        assert reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize(
        ("case", "reason"),
        [
            ("missing", "頻道不存在"),
            ("text", "不是語音頻道"),
            ("room", "這是目前存在的動態語音房間，不能當大廳"),
            ("long", "超過 100 個字元的上限"),
        ],
    )
    def test_invalid_returns_reason_and_not_added(self, scene, case, reason):
        channel_id, template = scene.lobby.id, None
        if case == "missing":
            channel_id = next_id()
        elif case == "text":
            channel_id = scene.channel.id
        elif case == "room":
            scene.rooms.add(scene.lobby.id)
        else:
            template = "字" * 101
        ctx = make_ctx(scene)

        reply = call(ctx, channel_id=str(channel_id), template=template)

        assert reason in reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize("delete_lobby", [False, True])
    def test_without_manage_channels(self, scene, delete_lobby):
        seed(scene, scene.lobby, "舊")
        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)
        scene.lobby.permissions_for = MagicMock(return_value=discord.Permissions.all())
        ctx = make_ctx(scene)

        reply = call(ctx, template="新", delete=delete_lobby)

        assert "Manage Channels" in reply
        assert ctx.deps.proposal == []

    def test_missing_bot_permissions_become_notes_and_do_not_block(self, scene):
        none = discord.Permissions.none()
        scene.lobby.permissions_for = MagicMock(return_value=none)
        scene.guild.me.guild_permissions = none
        consequences = [i.consequence for i in lobby_permission_issues(scene.lobby)]
        assert "無法建立房間" in consequences
        ctx = make_ctx(scene)

        call(ctx, channel_id=str(scene.lobby.id))

        item = item_of(ctx)
        notes = "\n".join(item.notes)
        assert all(c in notes for c in consequences), notes
        asyncio.run(item.apply(scene.guild))
        assert stored(scene) == (scene.lobby.id, None)


class TestConfirm:
    @pytest.mark.parametrize(
        ("case", "reason"),
        [
            ("deleted", "頻道不存在"),
            ("room", "這是目前存在的動態語音房間，不能當大廳"),
        ],
    )
    def test_became_invalid_before_confirm(self, scene, case, reason):
        from starDiscord.setting_changes.errors import SettingError

        ctx = make_ctx(scene)
        call(ctx, channel_id=str(scene.lobby.id))
        if case == "deleted":
            del scene.guild._channels[scene.lobby.id]
        else:
            scene.rooms.add(scene.lobby.id)

        with pytest.raises(SettingError) as caught:
            asyncio.run(item_of(ctx).apply(scene.guild))

        assert caught.value.reason == reason
        assert stored(scene) is None

    @pytest.mark.parametrize("delete_lobby", [False, True])
    def test_changed_from_dashboard_shows_current_value(self, scene, delete_lobby):
        from starDiscord.ai_chat.proposal import ProposalView

        seed(scene, scene.lobby, "打開時")
        ctx = make_ctx(scene)
        call(ctx, template=None if delete_lobby else "我要改的", delete=delete_lobby)
        seed(scene, scene.lobby, "後台改過")
        message = MagicMock(spec=discord.Message)
        message.id = next_id()
        message.edit = AsyncMock()

        async def confirm():
            view = ProposalView(
                bot=scene.bot, user_id=scene.speaker.id, guild=scene.guild, items=list(ctx.deps.proposal)
            )
            view.message = message
            [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
            await button.callback(make_interaction(scene.speaker, message))

        asyncio.run(confirm())

        shown = embed_text(message.edit.await_args.kwargs["embed"])
        assert "設定已被變更" in shown and "後台改過" in shown
        assert stored(scene) == (scene.lobby.id, "後台改過")
