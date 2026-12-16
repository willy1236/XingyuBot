"""A-18、A-19 審查發現的修正：送出慢時的更新觀察窗、查多台時單台失敗、節點回應慢、寫入路徑各自限流、請求節流、
期限從送出起算、同一則提案稍早提出的自動重啟。

沿用驗收測試的 fixture 與 helper（`test_mcserver_apply`、`test_mcserver_tools`）。
"""

from __future__ import annotations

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


class TestQueryPartialFailure:
    def test_one_server_failing_does_not_hide_others(self, scene):
        scene.mcsm.add("生存服", status=S.Running)
        scene.mcsm.add("創造服", status=S.Stopped)
        scene.mcsm.fail("get_server_detail", http_error(500))

        result = call(make_ctx(scene), "query_mcserver_status", server=None)

        assert isinstance(result, dict)
        assert [s.name for s in result["servers"]] == ["創造服"]
        assert result["unavailable"] == ["生存服"]


class TestSlowDaemon:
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
