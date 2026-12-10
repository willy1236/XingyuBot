"""A-18、A-19 審查發現的修正：送出慢時的更新觀察窗、查多台時單台失敗、節點回應慢、寫入路徑各自限流、請求節流、
期限從送出起算、同一則提案稍早提出的自動重啟。

沿用驗收測試的 fixture 與 helper（`test_mcserver_apply`、`test_mcserver_tools`）。
"""

from __future__ import annotations

import threading
import time

import pytest

from starlib.database.postgresql.enums import McsmInstanceStatus
from tests.ai_chat.mcsm_fakes import http_error
from tests.ai_chat.test_mcserver_apply import (  # noqa: F401  fixture
    confirm,
    fast_waits,
    propose,
    scene,
)
from tests.ai_chat.test_mcserver_tools import call, make_ctx

S = McsmInstanceStatus

UPDATE_DONE = "更新流程已結束，結果請查看 MCSManager 終端輸出"
NOT_CONFIRMED = "尚未確認完成，請查看伺服器狀態"
NODE_OFFLINE = "MCSManager 節點目前離線"
IDLE_NOTE = "自動重啟目前關閉，這個上限不會生效"


def slow_send(scene, seconds: float) -> None:
    """啟動、停止、更新的請求真的花 `seconds` 秒才回來（指令已生效）。"""
    scene.mcsm.after_action = lambda method, server: threading.Event().wait(seconds)


class TestUpdateStartWindow:
    def test_slow_send_does_not_eat_the_observation_window(self, scene):
        """送出更新花的時間超過觀察窗：仍要看到 Busy、等更新結束，後面的啟動照常執行。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        items = propose(scene, "update", "start")
        slow_send(scene, 0.3)  # fast_waits 的觀察窗是 0.2 秒

        result = confirm(scene, items)

        update, start = result.lines()
        assert update.startswith("✅") and UPDATE_DONE in update
        assert start.startswith("✅")
        assert s.status == S.Running


class TestDeadlineFromSend:
    def test_action_deadline_includes_send_time(self, scene):
        """期限從送出指令起算：送出花掉的時間也算在 200 秒裡。"""
        s = scene.mcsm.add("生存服", status=S.Stopped)
        s.start_steps = [S.Starting]
        items = propose(scene, "start")
        slow_send(scene, 0.5)  # fast_waits 的期限是 0.4 秒

        started = time.monotonic()
        result = confirm(scene, items)
        elapsed = time.monotonic() - started

        assert NOT_CONFIRMED in result.final
        assert elapsed < 0.75, elapsed


class TestQueryPartialFailure:
    def test_one_server_failing_does_not_hide_others(self, scene):
        scene.mcsm.add("生存服", status=S.Running)
        scene.mcsm.add("創造服", status=S.Stopped)
        scene.mcsm.fail("get_server_detail", http_error(500))

        result = call(make_ctx(scene), "query_mcserver_status", server=None)

        assert isinstance(result, dict)
        assert [s.name for s in result["servers"]] == ["創造服"]
        assert result["unavailable"] == ["生存服"]

    def test_all_failing_is_an_error(self, scene):
        scene.mcsm.add("生存服")
        scene.mcsm.add("創造服")
        scene.mcsm.fail("get_server_detail", http_error(500), http_error(500))

        result = call(make_ctx(scene), "query_mcserver_status", server=None)

        assert result == "MCSManager 拒絕了這個操作，請到 MCSManager 查看"


class TestSlowDaemon:
    def test_name_not_found_while_a_node_is_unresponsive(self, scene):
        """節點沒回應的實例只剩佔位項目、看不到名稱：說節點離線，不說沒有這台。"""
        scene.mcsm.add("創造服")
        scene.mcsm.add("生存服", offline_placeholder=True)

        assert call(make_ctx(scene), "query_mcserver_status", server="生存服") == NODE_OFFLINE

    def test_stop_sent_but_classified_missing_rereads(self, scene, monkeypatch):
        """停止送出後被分類成不存在（清單暫時缺這台）：重讀到停止中就當作已送出。"""
        from starlib import mcserver

        s = scene.mcsm.add("生存服", status=S.Running)
        items = propose(scene, "stop")
        real_send = mcserver.send

        def send_then_missing(server_id, action):
            real_send(server_id, action)
            raise mcserver.McServerMissing

        monkeypatch.setattr(mcserver, "send", send_then_missing)

        result = confirm(scene, items)

        assert result.lines()[0].startswith("✅")
        assert s.status == S.Stopped


class TestWritePaths:
    def test_different_paths_do_not_wait_for_each_other(self, mcsm):
        from starlib import mcserver

        s = mcsm.add("生存服", status=S.Stopped)
        mcserver.sleep(10)  # 讓先前測試留下的同路徑時間戳過期

        mcserver.send(s.server_id, "update")
        mcserver.set_event_setting(s.server_id, "autoRestart", True)

        [update] = mcsm.calls_of("update_server")
        [setting] = mcsm.calls_of("update_event_task")
        assert setting.at - update.at < 3


class TestPacing:
    def test_at_most_six_requests_per_second(self, mcsm):
        from starlib import mcserver

        s = mcsm.add("生存服")
        mcserver.sleep(10)

        for _ in range(20):
            mcserver.get(s.server_id)

        times = [c.at for c in mcsm.calls_of("get_server_detail")]
        assert max(sum(1 for t in times if start <= t < start + 1) for start in times) <= mcserver.REQUESTS_PER_SECOND


class TestIdleNote:
    @pytest.mark.parametrize("restart", [True, False])
    def test_earlier_call_in_same_proposal_counts(self, scene, restart):
        """同一則提案稍早已提出自動重啟的新值時，次數上限的附註看那個值。"""
        scene.mcsm.add("生存服", auto_restart=not restart)
        ctx = make_ctx(scene)

        call(
            ctx,
            "propose_mcserver_settings",
            server="生存服",
            auto_start=None,
            auto_restart=restart,
            auto_restart_max_times=None,
        )
        call(
            ctx,
            "propose_mcserver_settings",
            server="生存服",
            auto_start=None,
            auto_restart=None,
            auto_restart_max_times=5,
        )

        [_, limit] = ctx.deps.proposal
        assert (IDLE_NOTE in limit.notes) is (not restart)
