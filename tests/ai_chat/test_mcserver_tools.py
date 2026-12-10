"""A-18：`starDiscord/ai_chat/tools/mcserver.py` 的 `query_mcserver_status`、`propose_mcserver_action`，
只在 `mcserver_guilds` 提供（`prepare`）、`MCSERVER_RULES`、同一回應平行呼叫時依序執行（`sequential=True`）。

MCSM 用假物件（`mcsm` fixture），伺服器是否在 `mcserver_guilds` 由 `mcserver_guild` fixture 就地加入。
tool 直接以 `tool.function(ctx, ...)` 呼叫（同 A-11～A-14 的提案測試）；`prepare` 與依序執行用 FunctionModel 跑真的 `reply_agent`。

不能自動測（模型行為，要用真 Gemini 手動驗）：
- 程序在跑但 ping 不到時回答「啟動中」；之前問過仍重新查詢、不沿用對話紀錄（只驗 tool 每次都重查、規則有寫）。
- 不在 `mcserver_guilds` 時說這裡沒有提供、不編造狀態（只驗 tool 不存在、instructions 有那一句）。
- 「更新完幫我開」時模型依序呼叫更新再啟動；名稱對不到時反問；說明權限不足。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import discord
import pydantic_core
import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from starlib.database import PrivilegeLevel
from starlib.database.postgresql.enums import McsmInstanceStatus
from tests.ai_chat.fakes import make_bot, make_channel, make_guild, make_member, make_message
from tests.ai_chat.mcsm_fakes import (
    API_KEY,
    RCON_PASSWORD,
    SERVER_IP,
    SERVER_PORT,
    START_COMMAND,
    network_error,
)

S = McsmInstanceStatus

UNAVAILABLE = "目前連不到 MCSManager"
NODE_OFFLINE = "MCSManager 節點目前離線"
MC_PERMISSION_NAME = "Manage Channels 或 Level2"
ADDED = "已加入提案，等待發話者確認"
TOOL_NAMES = {"query_mcserver_status", "propose_mcserver_action"}


@pytest.fixture(autouse=True)
def fixed_persona(monkeypatch):
    from starlib.ai_chat import persona

    monkeypatch.setattr(persona, "system_prompt", lambda guild_id: "PERSONA")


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
    trigger = make_message(channel, speaker, "麥塊開了嗎", mentions=[bot.user])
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


def tool(name: str):
    from starDiscord.ai_chat.tools import mcserver as module

    [found] = [t for t in module.TOOLS if t.name == name]
    return found


def call(ctx, name: str, **kwargs):
    async def go():
        result = tool(name).function(ctx, **kwargs)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(go())


def as_text(result) -> str:
    """tool 回傳值交給模型時的樣子（字串原樣，其他照 pydantic 序列化）。"""
    if isinstance(result, str):
        return result
    return pydantic_core.to_json(result).decode()


def query(ctx, server=None):
    return call(ctx, "query_mcserver_status", server=server)


def propose(ctx, server, action):
    return call(ctx, "propose_mcserver_action", server=server, action=action)


def items(ctx) -> list:
    return list(ctx.deps.proposal)


def mc_tools():
    from starDiscord.ai_chat.tools import mcserver as module

    return module


# ── 只在 mcserver_guilds ──────────────────────────────────


def run_agent(scene, respond):
    from starDiscord.ai_chat.agent import ChatDeps, reply_agent

    deps = ChatDeps(
        bot=scene.bot, guild=scene.guild, channel=scene.channel, speaker=scene.speaker, trigger=scene.trigger
    )
    with reply_agent.override(model=FunctionModel(respond)):
        asyncio.run(reply_agent.run("對話", deps=deps))
    return deps


def seen_tools_and_instructions(scene):
    seen: dict = {}

    def respond(messages, info):
        seen["tools"] = {t.name for t in info.function_tools}
        seen["instructions"] = info.instructions or ""
        return ModelResponse(parts=[TextPart("好")])

    run_agent(scene, respond)
    return seen["tools"], seen["instructions"]


class TestOnlyInMcserverGuilds:
    def test_tools_registered(self):
        names = {t.name for t in mc_tools().TOOLS}
        assert TOOL_NAMES <= names

    def test_tools_offered_in_mcserver_guild(self, scene):
        tools, instructions = seen_tools_and_instructions(scene)

        assert TOOL_NAMES <= tools
        assert mc_tools_rules() in instructions

    def test_tools_absent_elsewhere(self, mcsm, privileges):
        bot = make_bot()
        guild = make_guild(bot)
        channel = make_channel(guild)
        speaker = make_member(guild)
        speaker.guild_permissions = discord.Permissions.all()
        other = SimpleNamespace(
            bot=bot, guild=guild, channel=channel, speaker=speaker, trigger=make_message(channel, speaker, "麥塊開了嗎")
        )

        tools, instructions = seen_tools_and_instructions(other)

        assert not (TOOL_NAMES & tools)
        assert mc_tools_rules() not in instructions
        assert "Minecraft" in instructions, "其他伺服器要附一句：這裡沒有提供 Minecraft 伺服器的查詢與操作"
        assert mcsm.calls == []


def mc_tools_rules() -> str:
    from starDiscord.ai_chat.agent import MCSERVER_RULES

    return MCSERVER_RULES


class TestRules:
    def test_rules_name_the_tools(self):
        rules = mc_tools_rules()
        assert "query_mcserver_status" in rules
        assert "propose_mcserver_action" in rules


# ── query_mcserver_status ─────────────────────────────────


class TestQuery:
    def test_returns_server_states(self, scene):
        from starlib.mcserver import ServerState

        scene.mcsm.add("生存服")
        scene.mcsm.add("創造服")

        result = query(make_ctx(scene))

        assert isinstance(result, list) and len(result) == 2
        assert all(isinstance(r, ServerState) for r in result)

    def test_any_member_gets_name_status_players(self, scene):
        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.mcsm.add("生存服", status=S.Running, players=4, max_players=20)
        scene.mcsm.add("創造服", status=S.Stopped)
        ctx = make_ctx(scene)

        out = as_text(query(ctx))

        assert "生存服" in out and "創造服" in out
        assert "4" in out
        assert ctx.deps.proposal == [], "查詢不需要確認"

    def test_starting_but_not_reachable_is_visible_to_model(self, scene):
        scene.mcsm.add("生存服", status=S.Running, ping_online=False)

        [state] = query(make_ctx(scene))

        assert state.status == S.Running and state.reachable is False

    def test_no_ip_or_secrets(self, scene):
        scene.mcsm.add("生存服", status=S.Running)

        out = as_text(query(make_ctx(scene)))

        for secret in (SERVER_IP, str(SERVER_PORT), RCON_PASSWORD, START_COMMAND, API_KEY, "secret-dir"):
            assert secret not in out

    def test_requeries_every_time(self, scene):
        s = scene.mcsm.add("生存服", status=S.Running)
        ctx = make_ctx(scene)
        query(ctx)
        s.status = S.Stopped

        [state] = query(ctx)

        assert state.status == S.Stopped
        assert len(scene.mcsm.calls_of("get_server_detail")) == 2

    @pytest.mark.parametrize("asked", ["203.0.113.5", "mc.example.com:25565", "不存在的服"])
    def test_unregistered_lists_names_and_connects_nowhere(self, scene, monkeypatch, asked):
        import socket

        def no_connect(*a, **k):
            raise AssertionError("不能對任意位址連線")

        monkeypatch.setattr(socket, "create_connection", no_connect)
        scene.mcsm.add("生存服")
        scene.mcsm.add("創造服")

        out = as_text(query(make_ctx(scene), asked))

        assert "生存服" in out and "創造服" in out
        assert scene.mcsm.calls_of("get_server_detail") == []

    def test_mcsm_unavailable(self, scene):
        scene.mcsm.fail("get_servers", network_error("auth"))

        out = as_text(query(make_ctx(scene)))

        assert UNAVAILABLE in out
        assert API_KEY not in out

    def test_node_offline(self, scene):
        scene.mcsm.placeholders = 1

        assert NODE_OFFLINE in as_text(query(make_ctx(scene)))

    def test_overall_deadline(self, scene, monkeypatch):
        """整體期限內沒回應就回連不到；期限含在 executor 排隊的時間，常數由測試縮短。"""
        import threading
        import time

        assert mc_tools().FIND_DEADLINE_SECONDS == 30
        monkeypatch.setattr(mc_tools(), "FIND_DEADLINE_SECONDS", 0.3)
        scene.mcsm.add("生存服")
        scene.mcsm.block_get_servers = threading.Event()
        try:
            started = time.monotonic()
            out = as_text(query(make_ctx(scene)))
            elapsed = time.monotonic() - started
        finally:
            scene.mcsm.block_get_servers.set()

        assert UNAVAILABLE in out
        assert elapsed < 2

    def test_runs_on_own_executor(self, scene):
        scene.mcsm.add("生存服")

        query(make_ctx(scene))

        for c in scene.mcsm.calls:
            assert not c.thread.startswith(("setting-db", "setting-subscribe", "asyncio_", "MainThread")), c.thread


# ── propose_mcserver_action ───────────────────────────────


class TestProposeAction:
    def test_schema(self):
        props = tool("propose_mcserver_action").tool_def.parameters_json_schema["properties"]
        assert set(props) == {"server", "action"}
        assert set(props["action"]["enum"]) == {"start", "stop", "update"}

    def test_sequential(self):
        assert tool("propose_mcserver_action").sequential is True

    def test_start(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)

        assert ADDED in propose(ctx, "生存服", "start")

        [item] = items(ctx)
        assert item.key == f"mcserver:{s.server_id}:start"
        assert item.label == "Minecraft 伺服器 生存服"
        assert (item.before, item.after) == ("離線", "運行")
        assert item.after_key is None
        assert item.slow is True
        assert item.permission == "mcserver_operator"

    def test_embed_line(self, scene):
        from starDiscord.ai_chat.proposal import proposal_embed
        from tests.ai_chat.fakes import embed_text

        scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)
        propose(ctx, "生存服", "start")

        assert "Minecraft 伺服器 生存服：離線 → 運行" in embed_text(proposal_embed(items(ctx)))

    def test_stop(self, scene):
        scene.mcsm.add("生存服", status=S.Running)
        ctx = make_ctx(scene)

        propose(ctx, "生存服", "stop")

        [item] = items(ctx)
        assert (item.before, item.after) == ("運行", "離線")

    def test_update(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)

        propose(ctx, "生存服", "update")

        [item] = items(ctx)
        assert (item.before, item.after) == ("離線", "更新")

    def test_level2_without_manage_channels(self, scene):
        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.privileges.levels[scene.speaker.id] = PrivilegeLevel.Level2
        scene.mcsm.add("生存服")
        ctx = make_ctx(scene)

        assert ADDED in propose(ctx, "生存服", "start")

    @pytest.mark.parametrize("mcsm_down", [False, True])
    def test_no_permission_does_not_query_mcsm(self, scene, mcsm_down):
        from starDiscord.ai_chat.proposal import permission_denied

        scene.speaker.guild_permissions = discord.Permissions(manage_guild=True)
        scene.mcsm.add("生存服")
        if mcsm_down:
            scene.mcsm.fail("get_servers", network_error("auth"))
        ctx = make_ctx(scene)

        reply = propose(ctx, "生存服", "start")

        assert reply == permission_denied("mcserver_operator")
        assert MC_PERMISSION_NAME in reply
        assert scene.mcsm.calls == []
        assert items(ctx) == []

    def test_chain_stop_update_start(self, scene):
        s = scene.mcsm.add("生存服", status=S.Running)
        ctx = make_ctx(scene)

        for action in ("stop", "update", "start"):
            assert ADDED in propose(ctx, "生存服", action)

        stop, update, start = items(ctx)
        prefix = f"mcserver:{s.server_id}:"
        assert [i.key for i in items(ctx)] == [prefix + "stop", prefix + "update", prefix + "start"]
        assert [(i.before, i.after) for i in items(ctx)] == [("運行", "離線"), ("離線", "更新"), ("離線", "運行")]
        assert [i.after_key for i in items(ctx)] == [None, prefix + "stop", prefix + "update"]

    def test_update_then_start(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)

        propose(ctx, "生存服", "update")
        propose(ctx, "生存服", "start")

        update, start = items(ctx)
        assert start.after_key == f"mcserver:{s.server_id}:update"
        assert (start.before, start.after) == ("離線", "運行")

    def test_after_key_only_within_same_server(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped)
        scene.mcsm.add("創造服", status=S.Stopped)
        ctx = make_ctx(scene)

        propose(ctx, "生存服", "start")
        propose(ctx, "創造服", "start")

        assert [i.after_key for i in items(ctx)] == [None, None]

    def test_same_action_already_proposed(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)
        propose(ctx, "生存服", "start")
        [first] = items(ctx)

        reply = propose(ctx, "生存服", "start")

        assert "這台伺服器的啟動已在提案中" in reply
        assert items(ctx) == [first] and items(ctx)[0] is first

    @pytest.mark.parametrize(
        ("status", "action"),
        [(S.Running, "start"), (S.Stopped, "stop"), (S.Starting, "start"), (S.Busy, "stop")],
    )
    def test_wrong_state_is_not_added(self, scene, status, action):
        scene.mcsm.add("生存服", status=status)
        ctx = make_ctx(scene)

        assert propose(ctx, "生存服", action)
        assert items(ctx) == []

    def test_start_after_start_in_proposal_is_rejected_by_expected_state(self, scene):
        """預期狀態取提案中最後一個動作的結束狀態：已排啟動後再要求停止可以，再要求更新不行。"""
        scene.mcsm.add("生存服", status=S.Stopped)
        ctx = make_ctx(scene)
        propose(ctx, "生存服", "start")

        assert "停止" in propose(ctx, "生存服", "update")
        assert len(items(ctx)) == 1
        assert ADDED in propose(ctx, "生存服", "stop")

    def test_update_running_without_stop_explains(self, scene):
        scene.mcsm.add("生存服", status=S.Running)
        ctx = make_ctx(scene)

        reply = propose(ctx, "生存服", "update")

        assert "停止" in reply
        assert items(ctx) == []

    def test_update_without_command_explains(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped, update_command="  ")
        ctx = make_ctx(scene)

        reply = propose(ctx, "生存服", "update")

        assert "更新指令" in reply
        assert items(ctx) == []

    @pytest.mark.parametrize("name", ["服", "不存在"])
    def test_ambiguous_or_unknown_name_lists_names(self, scene, name):
        scene.mcsm.add("生存服")
        scene.mcsm.add("創造服")
        ctx = make_ctx(scene)

        reply = as_text(propose(ctx, name, "start"))

        assert "生存服" in reply and "創造服" in reply
        assert items(ctx) == []

    def test_mcsm_errors_are_explained(self, scene):
        scene.mcsm.fail("get_servers", network_error("auth"))
        ctx = make_ctx(scene)

        reply = propose(ctx, "生存服", "start")

        assert UNAVAILABLE in reply and API_KEY not in reply
        assert items(ctx) == []

    def test_node_offline(self, scene):
        scene.mcsm.add("生存服")
        scene.mcsm.node_offline = True
        ctx = make_ctx(scene)

        assert NODE_OFFLINE in propose(ctx, "生存服", "start")


# ── 同一回應平行呼叫 ──────────────────────────────────────


class TestSequentialInOneResponse:
    def test_update_and_start_in_one_response(self, scene):
        """模型在同一個回應裡先發更新再發啟動：依發出順序執行，啟動看得到提案中的更新。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        returns: list[str] = []

        def respond(messages, info):
            done = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
            if done:
                returns.extend(str(p.content) for p in done)
                return ModelResponse(parts=[TextPart("好，請確認")])
            return ModelResponse(
                parts=[
                    ToolCallPart("propose_mcserver_action", {"server": "生存服", "action": "update"}),
                    ToolCallPart("propose_mcserver_action", {"server": "生存服", "action": "start"}),
                ]
            )

        deps = run_agent(scene, respond)

        prefix = f"mcserver:{s.server_id}:"
        assert [i.key for i in deps.proposal] == [prefix + "update", prefix + "start"]
        assert deps.proposal[1].after_key == prefix + "update"
        assert all(ADDED in r for r in returns), returns
