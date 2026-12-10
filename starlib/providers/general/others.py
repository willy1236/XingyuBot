from __future__ import annotations

import time
from typing import TYPE_CHECKING

from starlib.database import APIType, McsmInstanceStatus, McsmServerAction, McssServerAction, sqldb

from ..base import APICaller
from .models import MCSM_PLACEHOLDER_NAME, McsmInstance, McsmServerSummary, McssServer

if TYPE_CHECKING:
    # starlib.mcserver 在 import 時就要 starlib.instance 建好的 mcsm_api，執行期反向 import 會循環
    from starlib.mcserver import EventSetting


class McssAPI(APICaller):
    PORT = 25560
    base_url = f"http://localhost:{PORT}/api/v2"

    def __init__(self):
        super().__init__(headers={"apikey": sqldb.get_access_token(APIType.MCSS).access_token})

    def get_servers(self):
        r = self.get("servers")
        return [McssServer(**i) for i in r.json()] if r is not None else []

    def get_server_detail(self, server_id: str):
        r = self.get(f"servers/{server_id}")
        return McssServer(**r.json()) if r is not None else None

    def excute_action(self, server_id: str, action: McssServerAction):
        data = {"action": McssServerAction(action).value}
        self.post(f"servers/{server_id}/execute/action", data=data)
        return True

    def excute_command(self, server_id: str, command: str):
        data = {"command": command}
        r = self.post(f"servers/{server_id}/execute/command", data=data)
        return r.text


class McsManagerAPI(APICaller):
    PORT = 23333
    base_url = f"http://localhost:{PORT}/api"

    _action_endpoint = {
        McsmServerAction.Start: "open",
        McsmServerAction.Stop: "stop",
        McsmServerAction.Restart: "restart",
        McsmServerAction.Kill: "kill",
    }

    def __init__(self):
        super().__init__(headers={"X-Requested-With": "XMLHttpRequest"})
        self.apikey = sqldb.get_access_token(APIType.MCSMANAGER).access_token
        self._daemon_id: str | None = None

    @property
    def daemon_id(self):
        if self._daemon_id is None:
            r = self.get("auth", params={"apikey": self.apikey})
            instances = r.json()["data"]["instances"] if r is not None else []
            daemon_ids = {instance["daemonId"] for instance in instances}
            if len(daemon_ids) != 1:
                raise RuntimeError(f"預期只有一個 MCSManager 節點，但實際找到 {len(daemon_ids)} 個，請確認節點設定")
            self._daemon_id = daemon_ids.pop()
        return self._daemon_id

    def _get_daemon_ids_from_remote_services(self):
        """保留管理員端點的查詢方式，供未來需要服務資訊時使用。

        一般使用者沒有此端點權限；取得目前使用者可操作的 daemon 時，
        請改用 ``daemon_id``，它會透過 ``GET /api/auth`` 的 instances 判斷。
        """
        r = self.get("service/remote_services_list", params={"apikey": self.apikey})
        daemons = r.json()["data"] if r is not None else []
        return {daemon["uuid"] for daemon in daemons}

    def get_servers(self):
        """使用者可操作的實例；節點沒回應的實例以佔位項目（`MCSM_PLACEHOLDER_NAME`、狀態 Busy）列出。

        advanced 清單會逐台問節點，節點回應太慢的那台直接被略過，看起來就像實例不存在；
        所以再用不問節點的清單補上被略過的實例，讓呼叫端分得出「不存在」與「節點沒回應」。
        """
        r = self.get("auth", params={"apikey": self.apikey, "advanced": "true"})
        if r is None:
            return []
        servers = [McsmServerSummary(**instance) for instance in r.json()["data"]["instances"]]
        listed = {server.server_id for server in servers}
        r = self.get("auth", params={"apikey": self.apikey})
        for instance in r.json()["data"]["instances"] if r is not None else []:
            if instance["instanceUuid"] not in listed:
                servers.append(
                    McsmServerSummary(
                        instanceUuid=instance["instanceUuid"],
                        daemonId=instance["daemonId"],
                        nickname=MCSM_PLACEHOLDER_NAME,
                        status=McsmInstanceStatus.Busy,
                    )
                )
        return servers

    def get_server_detail(self, server_id: str):
        r = self.get("instance", params={"apikey": self.apikey, "uuid": server_id, "daemonId": self.daemon_id})
        return McsmInstance(**{**r.json()["data"], "daemonId": self.daemon_id}) if r is not None else None

    def excute_action(self, server_id: str, action: McsmServerAction):
        endpoint = self._action_endpoint[McsmServerAction(action)]
        self.get(
            f"protected_instance/{endpoint}",
            params={"apikey": self.apikey, "uuid": server_id, "daemonId": self.daemon_id},
        )
        return True

    def update_server(self, server_id: str):
        """讓 MCSManager 在背景執行實例設定的更新指令，實例須為停止狀態，執行期間狀態為 Busy。"""
        self.post(
            "protected_instance/asynchronous",
            data={"time": int(time.time() * 1000)},
            params={"apikey": self.apikey, "uuid": server_id, "daemonId": self.daemon_id, "task_name": "update"},
        )

    def update_event_task(self, server_id: str, setting: EventSetting, value: bool | int):
        """改一項實例的自動啟動／重啟設定；MCSM 保留 body 沒帶的欄位。

        不提供接受任意設定的方法：實例設定的其他欄位能改啟動指令、工作目錄與對外連線。
        """
        self.put(
            "protected_instance/instance_update",
            data={"eventTask": {setting: value}},
            params={"apikey": self.apikey, "uuid": server_id, "daemonId": self.daemon_id},
        )

    def excute_command(self, server_id: str, command: str):
        r = self.get(
            "protected_instance/command",
            params={"apikey": self.apikey, "uuid": server_id, "daemonId": self.daemon_id, "command": command},
        )
        return r.text if r is not None else None


class VirustotalAPI(APICaller):
    base_url = "https://www.virustotal.com/api/v3"

    def __init__(self):
        super().__init__(headers={"x-apikey": sqldb.get_access_token(APIType.Virustotal).access_token})

    def get_url_report(self, url: str):
        """取得網址的 Virustotal 報告"""
        r = self.post("urls", data={"url": url})
        return r.json()
