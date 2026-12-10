"""A-19：Minecraft 伺服器的自動啟動、自動重啟、自動重啟次數上限——`McsManagerAPI.update_event_task`、
`starlib.mcserver.set_event_setting`、`ServerState` 的三個欄位、`propose_mcserver_settings` 與 `McSettingChange.apply`。

MCSM 用假物件（`mcsm` fixture）；`update_event_task` 送出的 body 另以替換 `APICaller._request` 的方式驗。
約定：每個非 None 且與目前值不同的欄位一項，`key="mcserver:<server_id>:<setting>"`、`permission="mcserver_operator"`。

不能自動測：
- 次數上限 -1 顯示「不限」、0 顯示「不自動重啟」：查詢 tool 回 `ServerState` 原值，顯示由模型決定，要用真 Gemini 手動驗。
- 要求改啟動指令、工作目錄、環境變數或 RCON 時 bot 說明不能改：模型行為；這裡只驗 tool 沒有這些參數、規則有寫。
- 套用前後除了提案項目之外沒有欄位改變：依 MCSManager 版本行為，卡上指定在正式機手動比對；這裡只驗 bot 送出的 body。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import typing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib.database import PrivilegeLevel
from starlib.database.postgresql.enums import McsmInstanceStatus
from tests.ai_chat.fakes import (
    call_rendered_text,
    embed_text,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
)
from tests.ai_chat.mcsm_fakes import API_KEY, FAKE_CLOCK, http_error, network_error

S = McsmInstanceStatus

SETTINGS = ("autoStart", "autoRestart", "autoRestartMaxTimes")
UNAVAILABLE = "目前連不到 MCSManager"
NODE_OFFLINE = "MCSManager 節點目前離線"
NOT_EFFECTIVE = "設定沒有生效"
NOTE_RESTART_OFF = "自動重啟目前關閉，這個上限不會生效"
MC_PERMISSION_NAME = "Manage Channels 或 Level2"
ADDED = "已加入提案，等待發話者確認"


def mc():
    from starlib import mcserver

    return mcserver


# ── McsManagerAPI 與資料模型 ──────────────────────────────


class TestEventTaskModel:
    def _event_task(self, **extra):
        return {"autoStart": False, "autoRestart": True, "ignore": False, **extra}

    def test_max_times_parsed(self):
        from starlib.providers.general.models import McsmEventTask

        assert McsmEventTask(**self._event_task(autoRestartMaxTimes=5)).autoRestartMaxTimes == 5

    def test_null_and_missing_do_not_break_detail(self):
        """MCSM 舊設定把次數上限存成 null；不能讓 `get_server_detail` 驗證失敗、連面板一起壞掉。"""
        from starlib.providers.general.models import McsmEventTask

        assert McsmEventTask(**self._event_task(autoRestartMaxTimes=None)).autoRestartMaxTimes in (None, -1)
        assert McsmEventTask(**self._event_task()).autoRestartMaxTimes == -1

    def test_null_reads_as_unlimited(self, mcsm):
        mcsm.add("生存服", auto_restart_max_times=None)

        [state] = mc().find(None)

        assert state.auto_restart_max_times == -1


class TestUpdateEventTaskBody:
    def _api(self, monkeypatch):
        from starlib.providers.general.others import McsManagerAPI

        api = object.__new__(McsManagerAPI)
        api.headers = {}
        api.apikey = API_KEY
        api._daemon_id = "daemon-0001"
        sent: list = []

        def fake_request(method, endpoint, base_url=None, **kwargs):
            sent.append((method, endpoint, kwargs))
            response = MagicMock()
            response.status_code = 200
            response.json = MagicMock(return_value={"status": 200, "data": {}})
            return response

        monkeypatch.setattr(api, "_request", fake_request)
        return api, sent

    @pytest.mark.parametrize(
        ("setting", "value"), [("autoStart", True), ("autoRestart", False), ("autoRestartMaxTimes", 7)]
    )
    def test_body_has_only_that_setting(self, monkeypatch, setting, value):
        api, sent = self._api(monkeypatch)

        api.update_event_task("inst-1", setting, value)

        [(method, endpoint, kwargs)] = sent
        assert method == "PUT"
        assert endpoint.strip("/").endswith("protected_instance/instance_update")
        body = kwargs.get("json")
        if body is None:
            body = json.loads(kwargs["data"])
        assert body == {"eventTask": {setting: value}}
        params = kwargs.get("params") or {}
        assert params.get("uuid") == "inst-1" and params.get("daemonId") == "daemon-0001"

    def test_no_generic_config_writer(self):
        """不提供接受任意設定 body 的方法：會寫實例設定的只有 `update_event_task`。"""
        from starlib.providers.general.others import McsManagerAPI

        params = inspect.signature(McsManagerAPI.update_event_task).parameters
        assert list(params) == ["self", "server_id", "setting", "value"]
        writers = {name for name in dir(McsManagerAPI) if "config" in name.lower() or "instance_update" in name}
        assert writers == set()

    def test_event_setting_is_the_only_writable_list(self):
        assert typing.get_args(mc().EventSetting.__value__) == SETTINGS


# ── starlib.mcserver.set_event_setting ────────────────────


class TestSetEventSetting:
    def test_writes_one_setting(self, mcsm):
        s = mcsm.add("生存服")

        mc().set_event_setting(s.server_id, "autoRestart", True)

        assert [c.args for c in mcsm.calls_of("update_event_task")] == [(s.server_id, "autoRestart", True)]
        assert s.auto_restart is True

    def test_missing_instance(self, mcsm):
        mcsm.add("生存服")

        with pytest.raises(mc().McServerMissing):
            mc().set_event_setting("inst-gone", "autoStart", True)

    def test_rate_limited_is_resent_once(self, mcsm):
        s = mcsm.add("生存服")
        mcsm.fail("update_event_task", http_error(500, "protected_instance/instance_update"))

        mc().set_event_setting(s.server_id, "autoStart", True)

        first, second = mcsm.calls_of("update_event_task")
        assert second.at - first.at >= 3.5
        assert s.auto_start is True

    def test_500_twice_is_rejected(self, mcsm, caplog):
        s = mcsm.add("生存服")
        err = http_error(500, "protected_instance/instance_update")
        mcsm.fail("update_event_task", err, http_error(500, "protected_instance/instance_update"))

        with caplog.at_level(logging.WARNING), pytest.raises(mc().McServerRejected) as info:
            mc().set_event_setting(s.server_id, "autoStart", True)

        assert API_KEY not in str(info.value) and info.value.__cause__ is None
        assert len(mcsm.calls_of("update_event_task")) == 2

    @pytest.mark.parametrize(
        ("breakage", "error_name"), [("network", "McServerUnavailable"), ("node", "McServerNodeOffline")]
    )
    def test_classified(self, mcsm, breakage, error_name):
        s = mcsm.add("生存服")
        if breakage == "network":
            mcsm.fail("update_event_task", network_error("protected_instance/instance_update"))
        else:
            mcsm.node_offline = True

        with pytest.raises(getattr(mc(), error_name)):
            mc().set_event_setting(s.server_id, "autoStart", True)

    def test_same_path_spacing(self, mcsm):
        a = mcsm.add("生存服")
        b = mcsm.add("創造服")

        mc().set_event_setting(a.server_id, "autoStart", True)
        mc().set_event_setting(b.server_id, "autoStart", True)

        first, second = mcsm.calls_of("update_event_task")
        assert second.at - first.at >= 3
        assert FAKE_CLOCK.sleeps


class TestServerStateSettings:
    def test_fields(self, mcsm):
        mcsm.add("生存服", auto_start=True, auto_restart=False, auto_restart_max_times=150)

        [state] = mc().find(None)

        assert (state.auto_start, state.auto_restart, state.auto_restart_max_times) == (True, False, 150)


# ── tool ─────────────────────────────────────────────────


@pytest.fixture
def scene(mcsm, mcserver_guild, privileges):
    bot = make_bot()
    guild = make_guild(bot)
    mcserver_guild(guild.id)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_channels=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, "打開自動重啟", mentions=[bot.user])
    return SimpleNamespace(
        bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=trigger, mcsm=mcsm, privileges=privileges
    )


def make_ctx(scene):
    from starDiscord.ai_chat.deps import ChatDeps

    return SimpleNamespace(
        deps=ChatDeps(
            bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
        )
    )


def tools_module():
    from starDiscord.ai_chat.tools import mcserver as module

    return module


def the_tool():
    [found] = [t for t in tools_module().TOOLS if t.name == "propose_mcserver_settings"]
    return found


def call(ctx, server="生存服", **fields) -> str:
    args = {"auto_start": None, "auto_restart": None, "auto_restart_max_times": None} | fields

    async def go():
        result = the_tool().function(ctx, server=server, **args)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(go())


def by_key(ctx) -> dict:
    return {i.key: i for i in ctx.deps.proposal}


def key(server, setting: str) -> str:
    return f"mcserver:{server.server_id}:{setting}"


def confirm(scene, items) -> str:
    from starDiscord.ai_chat.proposal import ProposalView

    message = MagicMock(spec=discord.Message)
    message.id = next_id()
    message.edit = AsyncMock()

    async def go():
        view = ProposalView(user_id=scene.speaker.id, guild=scene.guild, items=list(items))
        view.message = message
        [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
        await button.callback(make_interaction(scene.speaker, message))

    asyncio.run(go())
    return call_rendered_text(message.edit.await_args)


def result_lines(shown: str) -> list[str]:
    return [line for line in shown.splitlines() if line.startswith(("✅", "❌"))]


class TestPropose:
    def test_schema(self):
        props = the_tool().tool_def.parameters_json_schema["properties"]
        assert set(props) == {"server", "auto_start", "auto_restart", "auto_restart_max_times"}
        expected = {"auto_start": "boolean", "auto_restart": "boolean", "auto_restart_max_times": "integer"}
        for name, kind in expected.items():
            types = {t.get("type") for t in props[name].get("anyOf", [props[name]])}
            assert types == {kind, "null"}, (name, props[name])

    def test_only_in_mcserver_guilds(self, mcsm, privileges):
        """`prepare` 在其他伺服器回 None。"""
        bot = make_bot()
        guild = make_guild(bot)
        channel = make_channel(guild)
        speaker = make_member(guild)
        deps_scene = SimpleNamespace(
            bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=make_message(channel, speaker, "x")
        )
        tool = the_tool()

        async def go(scene_):
            ctx = make_ctx(scene_)
            prepared = tool.prepare(ctx, tool.tool_def)
            return await prepared if inspect.isawaitable(prepared) else prepared

        assert tool.prepare is not None
        assert asyncio.run(go(deps_scene)) is None

    def test_prepare_keeps_it_in_mcserver_guild(self, scene):
        tool = the_tool()

        async def go():
            prepared = tool.prepare(make_ctx(scene), tool.tool_def)
            return await prepared if inspect.isawaitable(prepared) else prepared

        assert asyncio.run(go()) is not None

    def test_rules_mention_tool(self):
        from starDiscord.ai_chat.agent import MCSERVER_RULES

        assert "propose_mcserver_settings" in MCSERVER_RULES

    def test_auto_restart_on(self, scene):
        s = scene.mcsm.add("生存服")
        ctx = make_ctx(scene)

        assert ADDED in call(ctx, auto_restart=True)

        [item] = ctx.deps.proposal
        assert item.key == key(s, "autoRestart")
        assert item.permission == "mcserver_operator"
        from starDiscord.ai_chat.proposal import proposal_embed

        assert "Minecraft 伺服器 生存服：自動重啟：關閉 → 開啟" in embed_text(proposal_embed([item]))
        assert scene.mcsm.calls_of("update_event_task") == [], "提案時不寫入"

    def test_three_items_from_one_call_all_applied(self, scene):
        s = scene.mcsm.add("生存服")
        ctx = make_ctx(scene)

        call(ctx, auto_start=True, auto_restart=True, auto_restart_max_times=5)

        assert set(by_key(ctx)) == {key(s, name) for name in SETTINGS}
        shown = confirm(scene, ctx.deps.proposal)
        assert [line[0] for line in result_lines(shown)] == ["✅"] * 3
        assert (s.auto_start, s.auto_restart, s.auto_restart_max_times) == (True, True, 5)
        sent = sorted(c.args[1:] for c in scene.mcsm.calls_of("update_event_task"))
        assert sent == sorted([("autoStart", True), ("autoRestart", True), ("autoRestartMaxTimes", 5)])

    def test_same_as_current_not_added(self, scene):
        scene.mcsm.add("生存服", auto_start=True)
        ctx = make_ctx(scene)

        assert call(ctx, auto_start=True)
        assert ctx.deps.proposal == []

    def test_all_none_adds_nothing(self, scene):
        scene.mcsm.add("生存服")
        ctx = make_ctx(scene)

        assert call(ctx)
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize("value", [0, 101, -2, 1000])
    def test_out_of_range_rejects_whole_call(self, scene, value):
        scene.mcsm.add("生存服", auto_restart=True)
        ctx = make_ctx(scene)

        reply = call(ctx, auto_start=True, auto_restart_max_times=value)

        assert "-1" in reply and "100" in reply
        assert ctx.deps.proposal == []

    @pytest.mark.parametrize("value", [-1, 1, 100])
    def test_boundaries_accepted(self, scene, value):
        scene.mcsm.add("生存服", auto_restart=True, auto_restart_max_times=50)
        ctx = make_ctx(scene)

        assert ADDED in call(ctx, auto_restart_max_times=value)

    @pytest.mark.parametrize("current", [0, 150])
    def test_current_out_of_range_can_be_shown_and_changed(self, scene, current):
        s = scene.mcsm.add("生存服", auto_restart=True, auto_restart_max_times=current)
        ctx = make_ctx(scene)

        call(ctx, auto_restart_max_times=10)

        [item] = ctx.deps.proposal
        assert str(current) in item.before or (current == 0 and "不自動重啟" in item.before)
        assert result_lines(confirm(scene, ctx.deps.proposal))[0].startswith("✅")
        assert s.auto_restart_max_times == 10

    def test_note_when_restart_off(self, scene):
        scene.mcsm.add("生存服", auto_restart=False)
        ctx = make_ctx(scene)

        call(ctx, auto_restart_max_times=5)

        [item] = ctx.deps.proposal
        assert NOTE_RESTART_OFF in item.notes
        assert result_lines(confirm(scene, ctx.deps.proposal))[0].startswith("✅"), "提醒不擋套用"

    def test_note_when_turning_off_in_same_call(self, scene):
        s = scene.mcsm.add("生存服", auto_restart=True)
        ctx = make_ctx(scene)

        call(ctx, auto_restart=False, auto_restart_max_times=5)

        assert NOTE_RESTART_OFF in by_key(ctx)[key(s, "autoRestartMaxTimes")].notes

    def test_no_note_when_turning_on_in_same_call(self, scene):
        s = scene.mcsm.add("生存服", auto_restart=False)
        ctx = make_ctx(scene)

        call(ctx, auto_restart=True, auto_restart_max_times=5)

        assert NOTE_RESTART_OFF not in by_key(ctx)[key(s, "autoRestartMaxTimes")].notes

    def test_no_note_when_restart_on(self, scene):
        scene.mcsm.add("生存服", auto_restart=True)
        ctx = make_ctx(scene)

        call(ctx, auto_restart_max_times=5)

        [item] = ctx.deps.proposal
        assert NOTE_RESTART_OFF not in item.notes

    @pytest.mark.parametrize("mcsm_down", [False, True])
    def test_no_permission_does_not_query_mcsm(self, scene, mcsm_down):
        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)
        scene.mcsm.add("生存服")
        if mcsm_down:
            scene.mcsm.fail("get_servers", network_error("auth"))
        ctx = make_ctx(scene)

        reply = call(ctx, auto_restart=True)

        assert MC_PERMISSION_NAME in reply
        assert scene.mcsm.calls == []
        assert ctx.deps.proposal == []

    def test_level2_allowed(self, scene):
        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.privileges.levels[scene.speaker.id] = PrivilegeLevel.Level2
        scene.mcsm.add("生存服")
        ctx = make_ctx(scene)

        assert ADDED in call(ctx, auto_restart=True)

    @pytest.mark.parametrize("name", ["服", "不存在"])
    def test_name_not_unique(self, scene, name):
        scene.mcsm.add("生存服")
        scene.mcsm.add("創造服")
        ctx = make_ctx(scene)

        reply = call(ctx, server=name, auto_restart=True)

        assert "生存服" in reply and "創造服" in reply
        assert ctx.deps.proposal == []


class TestApply:
    def _proposed(self, scene, **fields):
        s = scene.mcsm.add("生存服", status=S.Running)
        ctx = make_ctx(scene)
        call(ctx, **fields)
        assert ctx.deps.proposal, "前提：提案已加入"
        return s, list(ctx.deps.proposal)

    def test_changed_by_someone_else(self, scene):
        s, items = self._proposed(scene, auto_restart=True)
        s.auto_restart = True

        shown = confirm(scene, items)

        assert "設定已被變更，目前：開啟" in shown
        assert scene.mcsm.calls_of("update_event_task") == []

    def test_conflict_only_that_item(self, scene):
        s, items = self._proposed(scene, auto_start=True, auto_restart=True)
        s.auto_start = True

        shown = confirm(scene, items)

        assert sorted(line[0] for line in result_lines(shown)) == ["✅", "❌"]
        assert s.auto_restart is True

    def test_instance_deleted(self, scene):
        s, items = self._proposed(scene, auto_restart=True)
        del scene.mcsm.servers[s.server_id]

        assert "設定已被變更，目前：伺服器已不存在" in confirm(scene, items)

    def test_not_effective(self, scene):
        s, items = self._proposed(scene, auto_restart=True)
        s.settings_take_effect = False

        shown = confirm(scene, items)

        assert result_lines(shown)[0].startswith("❌")
        assert NOT_EFFECTIVE in shown

    def test_lost_permission(self, scene):
        _, items = self._proposed(scene, auto_restart=True)
        scene.speaker.guild_permissions = discord.Permissions.none()

        shown = confirm(scene, items)

        assert "權限不足" in shown
        assert scene.mcsm.calls_of("update_event_task") == []

    @pytest.mark.parametrize(("breakage", "expected"), [("network", UNAVAILABLE), ("node", NODE_OFFLINE)])
    def test_mcsm_down_after_propose(self, scene, caplog, breakage, expected):
        _, items = self._proposed(scene, auto_restart=True)
        if breakage == "network":
            scene.mcsm.fail("get_server_detail", network_error())
        else:
            scene.mcsm.node_offline = True

        with caplog.at_level(logging.WARNING):
            shown = confirm(scene, items)

        assert expected in shown
        assert "套用失敗" not in shown
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert API_KEY not in shown and not any(API_KEY in r.getMessage() for r in caplog.records)

    def test_rate_limited_is_resent(self, scene):
        s, items = self._proposed(scene, auto_restart=True)
        scene.mcsm.fail("update_event_task", http_error(500, "protected_instance/instance_update"))

        shown = confirm(scene, items)

        assert result_lines(shown)[0].startswith("✅")
        assert len(scene.mcsm.calls_of("update_event_task")) == 2
        assert s.auto_restart is True

    @pytest.mark.parametrize(
        ("action_name", "waiting"), [("start", S.Starting), ("stop", S.Stopping), ("update", S.Busy)]
    )
    def test_not_blocked_by_actions_on_same_server(self, scene, monkeypatch, action_name, waiting):
        """同一台的啟停或更新還在等待時確認設定變更：設定不等那一項，直接重讀、寫入並寫回結果（使用者決定）。"""
        module = tools_module()
        monkeypatch.setattr(module, "POLL_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(module, "UPDATE_START_INTERVAL", 0.01)
        monkeypatch.setattr(module, "ACTION_DEADLINE_SECONDS", 3)
        monkeypatch.setattr(module, "UPDATE_DEADLINE_SECONDS", 3)
        initial = S.Running if action_name == "stop" else S.Stopped
        s = scene.mcsm.add("生存服", status=initial)
        s.start_steps = [S.Starting] * 150 + [S.Running]
        s.stop_steps = [S.Stopping] * 150 + [S.Stopped]
        s.update_steps = [S.Busy] * 150 + [S.Stopped]
        [action] = [t for t in module.TOOLS if t.name == "propose_mcserver_action"]
        action_ctx, setting_ctx = make_ctx(scene), make_ctx(scene)
        setting_message = MagicMock(spec=discord.Message)

        async def go():
            result = action.function(action_ctx, server="生存服", action=action_name)
            if inspect.isawaitable(result):
                await result
            result = the_tool().function(
                setting_ctx, server="生存服", auto_start=None, auto_restart=True, auto_restart_max_times=None
            )
            if inspect.isawaitable(result):
                await result

            from starDiscord.ai_chat.proposal import ProposalView

            async def press(items, message):
                message.id = next_id()
                message.edit = AsyncMock()
                view = ProposalView(user_id=scene.speaker.id, guild=scene.guild, items=list(items))
                view.message = message
                [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
                await button.callback(make_interaction(scene.speaker, message))

            first = asyncio.create_task(press(action_ctx.deps.proposal, MagicMock(spec=discord.Message)))
            await asyncio.sleep(0.05)
            await asyncio.wait_for(press(setting_ctx.deps.proposal, setting_message), 1)
            assert not first.done(), "前提：設定寫回時同一台的動作還在等待"
            await first

        asyncio.run(go())

        [write] = scene.mcsm.calls_of("update_event_task")
        assert write.status == waiting, "設定寫入不排在同一台的動作後面"
        assert s.auto_restart is True
        assert call_rendered_text(setting_message.edit.await_args_list[-1]).count("✅") == 1
