"""A-18、A-19：假的 MCSManager（替換 `starlib.mcserver.mcsm_api`）與 `starlib.mcserver` 用的假時鐘。

`FakeMcsm` 的方法與 `McsManagerAPI` 同名同參數，回傳同樣的 pydantic model；錯誤照真的 `APICaller` 丟
`APINetworkError`（訊息帶含 apikey 的網址，用來驗證錯誤不外洩），節點離線時 `daemon_id` 丟 `RuntimeError`。

伺服器狀態的推進：每台有一串 `script`，每次 `get_server_detail` 先取出一個狀態套上再回傳；
啟動、停止、更新各自把狀態與 script 換成該動作的預設過程（可由測試改）。
"""

from __future__ import annotations

import itertools
import threading
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests

from starlib.database.postgresql.enums import McsmInstanceStatus, McsmServerAction
from starlib.exceptions import APINetworkError
from starlib.providers.general.models import McsmInstance, McsmServerSummary

S = McsmInstanceStatus

API_KEY = "TESTAPIKEY-mcsm-0f1e2d3c"
DAEMON_ID = "daemon-0001"
SERVER_IP = "203.0.113.77"
SERVER_PORT = 25599
RCON_PASSWORD = "rcon-secret-pw-9988"
START_COMMAND = "java -Xmx8G -jar secret-start.jar"
PLACEHOLDER_NAME = "-- Unknown --"

_ids = itertools.count(1)


def _url(path: str) -> str:
    return f"http://localhost:23333/api/{path}?apikey={API_KEY}&daemonId={DAEMON_ID}"


def http_error(status: int, path: str = "instance") -> APINetworkError:
    """和 `APICaller._request` 對非 2xx 回應丟的例外同形。"""
    response = requests.Response()
    response.status_code = status
    response.reason = "Internal Server Error" if status == 500 else "Error"
    return APINetworkError(
        message=f"GET {_url(path)} 回傳狀態碼 {status}",
        original=requests.HTTPError(f"HTTP {status}: {response.reason}", response=response),
        original_message=f'{{"status":{status},"data":"操作失敗","url":"{_url(path)}"}}',
    )


def network_error(path: str = "instance") -> APINetworkError:
    """連線失敗或逾時：沒有 HTTP 狀態碼，`requests` 的例外字串含帶 apikey 的網址。"""
    exc = requests.ConnectionError(
        f"HTTPConnectionPool(host='localhost', port=23333): Read timed out. url: {_url(path)}"
    )
    return APINetworkError(message=f"GET {_url(path)}", original=exc, original_message=str(exc))


@dataclass
class FakeServer:
    nickname: str
    status: McsmInstanceStatus = S.Stopped
    server_id: str = field(default_factory=lambda: f"inst-{next(_ids):04d}-{uuid.uuid4().hex[:8]}")
    players: int = 0
    max_players: int = 20
    version: str = "1.21.4"
    #: None：運行時 Minecraft ping 得到，其他狀態 ping 不到
    ping_online: bool | None = None
    update_command: str = "bash update.sh"
    auto_start: bool = False
    auto_restart: bool = False
    #: None 模擬 MCSM 舊設定存成 null
    auto_restart_max_times: int | None = -1
    #: 每次 get_server_detail 先取出一個狀態套上
    script: list[McsmInstanceStatus] = field(default_factory=list)
    #: 啟動、停止、更新送出後的過程（第一個是送出當下的狀態）
    start_steps: list[McsmInstanceStatus] = field(default_factory=lambda: [S.Starting, S.Starting, S.Running])
    stop_steps: list[McsmInstanceStatus] = field(default_factory=lambda: [S.Stopping, S.Stopped])
    update_steps: list[McsmInstanceStatus] = field(default_factory=lambda: [S.Busy, S.Busy, S.Stopped])
    #: False：更新請求回成功但沒有進入 Busy（MCSM 的前置檢查失敗不回報）
    update_starts: bool = True
    #: True：清單裡這台變成節點離線的佔位，detail 回 500
    offline_placeholder: bool = False
    #: False：寫入設定回成功但值沒變
    settings_take_effect: bool = True

    def reachable(self) -> bool:
        if self.ping_online is not None:
            return self.ping_online
        return self.status == S.Running

    def instance_data(self) -> dict[str, Any]:
        return {
            "instanceUuid": self.server_id,
            "daemonId": DAEMON_ID,
            "config": {
                "nickname": self.nickname,
                "startCommand": START_COMMAND,
                "stopCommand": "stop",
                "cwd": "/srv/minecraft/secret-dir",
                "ie": "utf-8",
                "oe": "utf-8",
                "createDatetime": 1,
                "lastDatetime": 1,
                "type": "minecraft/java",
                "tag": [f"port:{SERVER_PORT}"],
                "endTime": 0,
                "fileCode": "utf-8",
                "processType": "general",
                "updateCommand": self.update_command,
                "actionCommandList": [],
                "crlf": 1,
                "docker": {
                    "containerName": "",
                    "image": "",
                    "memory": 0,
                    "ports": [],
                    "extraVolumes": [],
                    "networkMode": "bridge",
                    "networkAliases": [],
                    "cpusetCpus": "",
                    "cpuUsage": 0,
                    "workingDir": "",
                    "changeWorkdir": False,
                    "env": ["SECRET_ENV=1"],
                },
                "enableRcon": True,
                "rconPassword": RCON_PASSWORD,
                "rconPort": 25575,
                "rconIp": SERVER_IP,
                "terminalOption": {"haveColor": True, "pty": True},
                "eventTask": {
                    "autoStart": self.auto_start,
                    "autoRestart": self.auto_restart,
                    "ignore": False,
                    "autoRestartMaxTimes": self.auto_restart_max_times,
                },
                "pingConfig": {"ip": SERVER_IP, "port": SERVER_PORT, "type": 1},
            },
            "info": {
                "currentPlayers": self.players,
                "fileLock": 0,
                "maxPlayers": self.max_players,
                "openFrpStatus": False,
                "playersChart": [],
                "version": self.version,
                "mcPingOnline": self.reachable(),
            },
            "started": 1,
            "status": int(self.status),
        }


@dataclass
class Call:
    method: str
    args: tuple
    thread: str
    #: 呼叫當下這台伺服器的狀態（沒有對應伺服器時為 None）
    status: McsmInstanceStatus | None
    #: 呼叫當下 `FAKE_CLOCK` 的時間（`starlib.mcserver` 看到的時鐘）
    at: float


class FakeClock:
    """`starlib.mcserver` 的 `monotonic`／`sleep` 替身：sleep 不真的睡，只把時間往前推。

    全部測試共用一個只增不減的時鐘：`starlib.mcserver` 的模組層級時間戳會跨測試留著，時鐘倒退會讓之後的呼叫等很久。
    """

    def __init__(self) -> None:
        self.now = 1_000_000_000.0
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += max(seconds, 0)


FAKE_CLOCK = FakeClock()


class FakeMcsm:
    def __init__(self) -> None:
        self.servers: dict[str, FakeServer] = {}
        self.placeholders = 0
        self.node_offline = False
        self.calls: list[Call] = []
        #: 每個方法下幾次呼叫要丟的例外；(例外, 是否在動作生效之後才丟)
        self._failures: dict[str, deque[tuple[BaseException, bool]]] = defaultdict(deque)
        #: 每次啟動、停止、更新生效後呼叫，參數是 (方法名, 伺服器)
        self.after_action: Callable[[str, FakeServer], None] | None = None
        #: get_server_detail 每次的延遲（秒，真的睡）
        self.detail_delay = 0.0
        #: 設定後 get_servers 會卡住到這個 event 被 set（最多 5 秒）
        self.block_get_servers: threading.Event | None = None
        self._lock = threading.RLock()

    # ── 測試用的設定 ──

    def add(self, nickname: str, **kwargs) -> FakeServer:
        server = FakeServer(nickname=nickname, **kwargs)
        self.servers[server.server_id] = server
        return server

    def fail(self, method: str, *errors: BaseException, after_effect: bool = False) -> None:
        for err in errors:
            self._failures[method].append((err, after_effect))

    def calls_of(self, method: str) -> list[Call]:
        return [c for c in self.calls if c.method == method]

    # ── 內部 ──

    def _record(self, method: str, *args) -> None:
        server = self.servers.get(args[0]) if args and isinstance(args[0], str) else None
        self.calls.append(
            Call(
                method,
                args,
                threading.current_thread().name,
                server.status if server else None,
                FAKE_CLOCK.monotonic(),
            )
        )

    def _pop_failure(self, method: str, *, after_effect: bool) -> None:
        queue = self._failures[method]
        if queue and queue[0][1] == after_effect:
            err, _ = queue.popleft()
            raise err

    def _require_daemon(self) -> str:
        if self.node_offline:
            raise RuntimeError("預期只有一個 MCSManager 節點，但實際找到 0 個，請確認節點設定")
        return DAEMON_ID

    def _server(self, server_id: str, path: str) -> FakeServer:
        server = self.servers.get(server_id)
        if server is None or server.offline_placeholder:
            # MCSM 對不存在的實例回 500 而不是 404
            raise http_error(500, path)
        return server

    # ── McsManagerAPI 的介面 ──

    @property
    def daemon_id(self) -> str:
        return self._require_daemon()

    def get_servers(self) -> list[McsmServerSummary]:
        with self._lock:
            self._record("get_servers")
            self._pop_failure("get_servers", after_effect=False)
            block = self.block_get_servers
        if block is not None:
            block.wait(5)
        with self._lock:
            items = []
            for s in self.servers.values():
                if s.offline_placeholder:
                    items.append(
                        {
                            "instanceUuid": s.server_id,
                            "daemonId": DAEMON_ID,
                            "nickname": PLACEHOLDER_NAME,
                            "status": int(S.Busy),
                        }
                    )
                else:
                    items.append(
                        {
                            "instanceUuid": s.server_id,
                            "daemonId": DAEMON_ID,
                            "nickname": s.nickname,
                            "status": int(s.status),
                        }
                    )
            for i in range(self.placeholders):
                items.append(
                    {
                        "instanceUuid": f"placeholder-{i}",
                        "daemonId": DAEMON_ID,
                        "nickname": PLACEHOLDER_NAME,
                        "status": int(S.Busy),
                    }
                )
            return [McsmServerSummary(**item) for item in items]

    def get_server_detail(self, server_id: str) -> McsmInstance | None:
        if self.detail_delay:
            threading.Event().wait(self.detail_delay)
        with self._lock:
            self._record("get_server_detail", server_id)
            self._require_daemon()
            self._pop_failure("get_server_detail", after_effect=False)
            server = self._server(server_id, "instance")
            if server.script:
                server.status = server.script.pop(0)
            return McsmInstance(**server.instance_data())

    def excute_action(self, server_id: str, action: McsmServerAction) -> bool:
        with self._lock:
            self._record("excute_action", server_id, McsmServerAction(action))
            self._require_daemon()
            self._pop_failure("excute_action", after_effect=False)
            server = self._server(server_id, "protected_instance/open")
            if action == McsmServerAction.Start:
                if server.status != S.Stopped:
                    raise http_error(500, "protected_instance/open")
                server.status, *server.script = server.start_steps
            elif action == McsmServerAction.Stop:
                if server.status != S.Running:
                    raise http_error(500, "protected_instance/stop")
                server.status, *server.script = server.stop_steps
            else:
                raise AssertionError(f"AI 不該送出 {action!r}")
            if self.after_action:
                self.after_action("excute_action", server)
            self._pop_failure("excute_action", after_effect=True)
            return True

    def update_server(self, server_id: str) -> None:
        with self._lock:
            self._record("update_server", server_id)
            self._require_daemon()
            self._pop_failure("update_server", after_effect=False)
            server = self._server(server_id, "protected_instance/asynchronous")
            if server.update_starts and server.status == S.Stopped and server.update_command.strip():
                server.status, *server.script = server.update_steps
            if self.after_action:
                self.after_action("update_server", server)
            self._pop_failure("update_server", after_effect=True)

    def update_event_task(self, server_id: str, setting: str, value: bool | int) -> None:
        with self._lock:
            self._record("update_event_task", server_id, setting, value)
            self._require_daemon()
            self._pop_failure("update_event_task", after_effect=False)
            server = self._server(server_id, "protected_instance/instance_update")
            attr = {
                "autoStart": "auto_start",
                "autoRestart": "auto_restart",
                "autoRestartMaxTimes": "auto_restart_max_times",
            }[setting]
            if server.settings_take_effect:
                setattr(server, attr, value)
            self._pop_failure("update_event_task", after_effect=True)

    def excute_command(self, server_id: str, command: str):
        raise AssertionError("AI 不能送出遠端指令")
