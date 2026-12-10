"""A-18：`McServerChange.apply`——確認後重讀、送出、等待目標狀態，前後相依、伺服器級 lock、錯誤轉換、等待期限。

提案經 `propose_mcserver_action` 建立，再以 `ProposalView` 按「確認」套用（同 A-14 的寫法），結果從 `message.edit` 讀。
等待用 `tools/mcserver.py` 的模組常數（`fast_waits` 縮短成毫秒級），不真的等 200／800 秒；
`starlib.mcserver` 的限流等待經假時鐘，不真的睡。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib.database import PrivilegeLevel
from starlib.database.postgresql.enums import McsmInstanceStatus, McsmServerAction
from tests.ai_chat.fakes import (
    call_rendered_text,
    make_bot,
    make_channel,
    make_guild,
    make_interaction,
    make_member,
    make_message,
    next_id,
)
from tests.ai_chat.mcsm_fakes import API_KEY, http_error, network_error

S = McsmInstanceStatus

UNAVAILABLE = "目前連不到 MCSManager"
NODE_OFFLINE = "MCSManager 節點目前離線"
REJECTED = "MCSManager 拒絕了這個操作，請到 MCSManager 查看"
NOT_CONFIRMED = "尚未確認完成，請查看伺服器狀態"
UPDATE_DONE = "更新流程已結束，結果請查看 MCSManager 終端輸出"
UPDATE_NOT_STARTED = "更新沒有開始，請到 MCSManager 查看"
UPDATE_NOT_FINISHED = "更新仍未結束，請到 MCSManager 確認進度"
NO_UPDATE_COMMAND = "這台伺服器沒有設定更新指令"
LABEL = "Minecraft 伺服器 生存服"


@pytest.fixture
def fast_waits(monkeypatch):
    from starDiscord.ai_chat.tools import mcserver as module

    assert (module.ACTION_DEADLINE_SECONDS, module.UPDATE_DEADLINE_SECONDS) == (200, 800)
    assert (module.POLL_INTERVAL_SECONDS, module.UPDATE_START_SECONDS, module.UPDATE_START_INTERVAL) == (10, 15, 1)
    monkeypatch.setattr(module, "ACTION_DEADLINE_SECONDS", 0.4)
    monkeypatch.setattr(module, "UPDATE_DEADLINE_SECONDS", 0.5)
    monkeypatch.setattr(module, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(module, "UPDATE_START_SECONDS", 0.2)
    monkeypatch.setattr(module, "UPDATE_START_INTERVAL", 0.01)
    return module


@pytest.fixture
def scene(mcsm, mcserver_guild, privileges, fast_waits):
    bot = make_bot()
    guild = make_guild(bot)
    mcserver_guild(guild.id)
    channel = make_channel(guild)
    speaker = make_member(guild, name="管理員")
    speaker.guild_permissions = discord.Permissions(manage_channels=True)
    members = {speaker.id: speaker}
    guild.get_member = lambda uid: members.get(uid)
    trigger = make_message(channel, speaker, "開服", mentions=[bot.user])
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


def propose(scene, *actions, server="生存服") -> list:
    """依序提出動作，回傳提案項目。"""
    from starDiscord.ai_chat.tools import mcserver as module

    [tool] = [t for t in module.TOOLS if t.name == "propose_mcserver_action"]
    ctx = make_ctx(scene)

    async def go():
        for action in actions:
            result = tool.function(ctx, server=server, action=action)
            if inspect.isawaitable(result):
                await result

    asyncio.run(go())
    assert len(ctx.deps.proposal) == len(actions), "前提：提案都加入了"
    return list(ctx.deps.proposal)


class Confirmed:
    def __init__(self, message):
        self.message = message

    def edits(self) -> list[str]:
        return [call_rendered_text(c) for c in self.message.edit.await_args_list]

    @property
    def final(self) -> str:
        return self.edits()[-1]

    def lines(self) -> list[str]:
        """最後結果裡每個項目的一段（項目那一行加上小字）。"""
        blocks: list[str] = []
        for line in self.final.splitlines():
            if line.startswith(("✅", "❌", "⏳")):
                blocks.append(line)
            elif blocks and line.startswith("-# "):
                blocks[-1] += "\n" + line
        return blocks


def new_message():
    message = MagicMock(spec=discord.Message)
    message.id = next_id()
    message.edit = AsyncMock()
    return message


async def press_confirm(scene, items, message):
    from starDiscord.ai_chat.proposal import ProposalView

    view = ProposalView(user_id=scene.speaker.id, guild=scene.guild, items=list(items))
    view.message = message
    [button] = [c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "確認"]
    await button.callback(make_interaction(scene.speaker, message))


def confirm(scene, items) -> Confirmed:
    message = new_message()
    asyncio.run(press_confirm(scene, items, message))
    return Confirmed(message)


def assert_no_error_logs_or_key(caplog, result: Confirmed) -> None:
    assert "套用失敗" not in result.final
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], "MCSM 錯誤不送 Sentry"
    for text in [*result.edits(), *(r.getMessage() + (r.exc_text or "") for r in caplog.records)]:
        assert API_KEY not in text and "apikey" not in text


# ── 啟動、停止 ────────────────────────────────────────────


class TestStartStop:
    def test_start_waits_until_running(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert s.status == S.Running
        assert [c.args for c in scene.mcsm.calls_of("excute_action")] == [(s.server_id, McsmServerAction.Start)]
        assert "⏳ 套用中" in result.edits()[0], "等待中先寫回套用中"

    def test_stop_waits_until_stopped(self, scene):
        s = scene.mcsm.add("生存服", status=S.Running)
        items = propose(scene, "stop")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert s.status == S.Stopped

    def test_not_done_before_deadline(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.start_steps = [S.Starting]
        items = propose(scene, "start")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert NOT_CONFIRMED in result.final

    def test_deadline_counts_from_send_not_request_count(self, scene):
        """單次查詢很慢時，期限仍以送出起算的秒數計，不是查詢次數乘間隔。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.start_steps = [S.Starting]
        items = propose(scene, "start")
        scene.mcsm.after_action = lambda method, server: setattr(scene.mcsm, "detail_delay", 0.1)

        started = time.monotonic()
        result = confirm(scene, items)
        elapsed = time.monotonic() - started

        assert NOT_CONFIRMED in result.final
        assert elapsed < 1.5, elapsed

    def test_request_timeout_but_actually_starting(self, scene, caplog):
        """啟動請求逾時（被自動重送、第二次被拒），重讀已在啟動：當作已送出，等到運行標 ✅。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        scene.mcsm.fail("excute_action", network_error("protected_instance/open"), after_effect=True)

        with caplog.at_level(logging.WARNING):
            result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert s.status == S.Running
        assert_no_error_logs_or_key(caplog, result)

    def test_rejected(self, scene, caplog):
        scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        scene.mcsm.fail("excute_action", http_error(500, "protected_instance/open"))

        with caplog.at_level(logging.WARNING):
            result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert REJECTED in result.final
        assert_no_error_logs_or_key(caplog, result)

    def test_poll_failures_are_tolerated(self, scene, caplog):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")

        def flaky(method, server):
            scene.mcsm.fail("get_server_detail", network_error(), http_error(500))

        scene.mcsm.after_action = flaky

        with caplog.at_level(logging.WARNING):
            result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert s.status == S.Running
        assert_no_error_logs_or_key(caplog, result)


# ── 確認前的變化 ──────────────────────────────────────────


class TestChangedBeforeConfirm:
    def test_status_changed(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        s.status = S.Running

        result = confirm(scene, items)

        assert "設定已被變更，目前：運行" in result.final
        assert scene.mcsm.calls_of("excute_action") == []

    def test_instance_deleted(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        del scene.mcsm.servers[s.server_id]

        result = confirm(scene, items)

        assert "設定已被變更，目前：伺服器已不存在" in result.final
        assert scene.mcsm.calls_of("excute_action") == []

    def test_lost_permission(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        scene.speaker.guild_permissions = discord.Permissions.none()
        calls_before = len(scene.mcsm.calls)

        result = confirm(scene, items)

        assert "權限不足" in result.final
        assert scene.mcsm.calls[calls_before:] == [], "權限不足時不查也不送"

    def test_level2_still_allowed(self, scene):
        scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        scene.speaker.guild_permissions = discord.Permissions.none()
        scene.privileges.levels[scene.speaker.id] = PrivilegeLevel.Level2

        result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")

    @pytest.mark.parametrize(
        ("breakage", "expected"),
        [("node_offline", NODE_OFFLINE), ("unavailable", UNAVAILABLE)],
    )
    def test_mcsm_down_after_propose(self, scene, caplog, breakage, expected):
        scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "start")
        if breakage == "node_offline":
            scene.mcsm.node_offline = True
        else:
            scene.mcsm.fail("get_server_detail", network_error())

        with caplog.at_level(logging.WARNING):
            result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert expected in result.final
        assert scene.mcsm.calls_of("excute_action") == []
        assert_no_error_logs_or_key(caplog, result)


# ── 更新 ─────────────────────────────────────────────────


class TestUpdate:
    def test_update_until_busy_ends(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert UPDATE_DONE in result.final
        assert [c.args for c in scene.mcsm.calls_of("update_server")] == [(s.server_id,)]

    def test_update_never_started(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.update_starts = False
        items = propose(scene, "update")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert UPDATE_NOT_STARTED in result.final

    def test_state_changed_instead_of_update(self, scene):
        """送出前一刻有人用面板啟動了伺服器：更新沒進入 Busy、狀態已變。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.update_starts = False
        items = propose(scene, "update")

        def someone_started(method, server):
            if method == "update_server":
                server.status = S.Running

        scene.mcsm.after_action = someone_started

        result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert "設定已被變更，目前：運行" in result.final

    def test_update_not_finished_before_deadline(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.update_steps = [S.Busy]
        items = propose(scene, "update")

        result = confirm(scene, items)

        assert result.lines()[0].startswith("❌")
        assert UPDATE_NOT_FINISHED in result.final

    def test_update_command_cleared_before_confirm(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update")
        s.update_command = ""

        result = confirm(scene, items)

        assert NO_UPDATE_COMMAND in result.final
        assert scene.mcsm.calls_of("update_server") == []

    def test_rate_limited_update_is_resent(self, scene, caplog):
        """面板剛用同一個帳號送出更新（3 秒內）：MCSM 回 500，等一下重送一次，不標失敗。"""
        scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update")
        scene.mcsm.fail("update_server", http_error(500, "protected_instance/asynchronous"))

        with caplog.at_level(logging.WARNING):
            result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert len(scene.mcsm.calls_of("update_server")) == 2
        assert_no_error_logs_or_key(caplog, result)


# ── 前後相依 ──────────────────────────────────────────────


def skipped(after: str) -> str:
    return f"前一項（{LABEL}：{after}）沒有完成，這項沒有執行"


class TestChain:
    def test_update_then_start(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update", "start")

        result = confirm(scene, items)

        assert [b[0] for b in result.lines()] == ["✅", "✅"]
        methods = [c.method for c in scene.mcsm.calls if c.method in ("update_server", "excute_action")]
        assert methods == ["update_server", "excute_action"]
        [start] = scene.mcsm.calls_of("excute_action")
        assert start.status == S.Stopped, "更新流程結束後才啟動"
        assert s.status == S.Running

    def test_stop_update_start(self, scene):
        s = scene.mcsm.add("生存服", status=S.Running)
        items = propose(scene, "stop", "update", "start")

        result = confirm(scene, items)

        assert [b[0] for b in result.lines()] == ["✅", "✅", "✅"]
        assert s.status == S.Running

    @pytest.mark.parametrize("failure", ["timeout", "rejected", "command_cleared"])
    def test_update_failed_start_not_sent(self, scene, failure):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update", "start")
        if failure == "timeout":
            s.update_steps = [S.Busy]
        elif failure == "rejected":
            scene.mcsm.fail(
                "update_server",
                http_error(500, "protected_instance/asynchronous"),
                http_error(500, "protected_instance/asynchronous"),
            )
        else:
            s.update_command = ""

        result = confirm(scene, items)

        update_line, start_line = result.lines()
        assert update_line.startswith("❌")
        assert start_line.startswith("❌") and skipped("更新") in start_line
        assert scene.mcsm.calls_of("excute_action") == []

    def test_stop_conflict_skips_start(self, scene):
        """「停掉再開」：確認前已被別人停掉，停止那項衝突，啟動不執行。"""
        s = scene.mcsm.add("生存服", status=S.Running)
        items = propose(scene, "stop", "start")
        s.status = S.Stopped

        result = confirm(scene, items)

        stop_line, start_line = result.lines()
        assert "設定已被變更，目前：離線" in stop_line
        assert skipped("離線") in start_line
        assert scene.mcsm.calls_of("excute_action") == []


# ── 與其他項目、其他提案一起 ─────────────────────────────


class TestOrderingAndLock:
    def test_other_items_written_back_first(self, scene):
        from tests.ai_chat.test_proposal_sequence import fast

        scene.speaker.guild_permissions = discord.Permissions(manage_channels=True, manage_guild=True)
        scene.mcsm.add("生存服", status=S.Stopped)
        [mc_item] = propose(scene, "start")
        persona = fast(key="persona", label="AI 人格微調")

        result = confirm(scene, [mc_item, persona])

        first = result.edits()[0]
        assert any(line.startswith("✅") and "AI 人格微調" in line for line in first.splitlines())
        assert "⏳ 套用中" in first
        assert len(result.edits()) == 2
        assert all(b.startswith("✅") for b in result.lines())

    def test_two_proposals_start_same_server(self, scene):
        s = scene.mcsm.add("生存服", status=S.Stopped)
        first_items = propose(scene, "start")
        second_items = propose(scene, "start")
        first_msg, second_msg = new_message(), new_message()

        async def go():
            await asyncio.gather(
                press_confirm(scene, first_items, first_msg),
                press_confirm(scene, second_items, second_msg),
            )

        asyncio.run(go())

        first, second = Confirmed(first_msg), Confirmed(second_msg)
        assert first.lines()[0].startswith("✅")
        assert "設定已被變更，目前：運行" in second.final
        assert "拒絕" not in second.final
        assert len(scene.mcsm.calls_of("excute_action")) == 1
        assert s.status == S.Running

    def test_query_answers_while_three_servers_wait(self, scene, fast_waits, monkeypatch):
        """三台在等待時查狀態，不排在等待後面；等待不佔 executor（也不佔 DB executor）。"""
        from starDiscord.setting_changes import run_db

        monkeypatch.setattr(fast_waits, "ACTION_DEADLINE_SECONDS", 1.5)
        monkeypatch.setattr(fast_waits, "POLL_INTERVAL_SECONDS", 0.05)
        names = ["一服", "二服", "三服"]
        for name in names:
            scene.mcsm.add(name, status=S.Stopped).start_steps = [S.Starting]
        proposals = [propose(scene, "start", server=name) for name in names]
        [query] = [t for t in fast_waits.TOOLS if t.name == "query_mcserver_status"]

        async def go():
            waits = [asyncio.create_task(press_confirm(scene, items, new_message())) for items in proposals]
            await asyncio.sleep(0.3)
            started = time.monotonic()
            states = await query.function(make_ctx(scene), server=None)
            query_elapsed = time.monotonic() - started
            started = time.monotonic()
            await run_db(lambda: None)
            db_elapsed = time.monotonic() - started
            await asyncio.gather(*waits)
            return states, query_elapsed, db_elapsed

        states, query_elapsed, db_elapsed = asyncio.run(go())

        assert isinstance(states, list) and len(states) == 3
        assert query_elapsed < 0.5 and db_elapsed < 0.2
        assert not any(c.thread.startswith("setting-db") for c in scene.mcsm.calls)
