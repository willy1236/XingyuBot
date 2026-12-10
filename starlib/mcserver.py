"""MCSManager 單次呼叫的唯一入口：查詢、啟停、更新與實例設定寫入。

同步函式，由呼叫端放 thread；這裡不等待狀態變化，等待由呼叫端在 async 層做。
例外例外：MCSM 的寫入端點每 3 秒限一次，同路徑的寫入會在這裡睡到間隔滿足，撞到限流也在這裡重送一次。

對外只有 `ServerState` 與四種例外。`McsmInstance.config` 含 `rconPassword` 與各種指令，
`requests` 的例外字串含帶 `apikey` 的網址，兩者都不得離開本模組。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from starlib.database import McsmInstanceStatus, McsmServerAction
from starlib.exceptions import APINetworkError
from starlib.instance import mcsm_api

_log = logging.getLogger(__name__)

type Action = Literal["start", "stop", "update"]
#: 唯一能用對話寫入的實例設定；`McsManagerAPI.update_event_task` 只接受這幾個
type EventSetting = Literal["autoStart", "autoRestart", "autoRestartMaxTimes"]

#: 撞到 MCSM 每 3 秒一次的限流時，隔這麼久重送一次
RATE_LIMIT_RETRY_SECONDS = 3.5
#: 同一個寫入路徑兩次呼叫的最短間隔（MCSM 以使用者加路徑限流，不分實例）
WRITE_INTERVAL_SECONDS = 3.0
#: 逐台查細節的間隔：MCSM 每個 session 每秒最多 8 次請求，bot 所有呼叫共用 `requests.Session` 的 cookie
DETAIL_INTERVAL_SECONDS = 0.125

#: 節點離線時 MCSM 在清單裡放的佔位項目
_PLACEHOLDER_NAME = "-- Unknown --"
_NAME_LIMIT = 64
_UNAVAILABLE_STATUS = {502, 503, 504}

_UPDATE_PATH = "protected_instance/asynchronous"
_SETTING_PATH = "protected_instance/instance_update"


class McServerError(Exception):
    """MCSM 呼叫失敗；`message` 是可以直接給成員看的中文。"""

    message: str = ""

    def __init__(self) -> None:
        super().__init__(self.message)


class McServerUnavailable(McServerError):
    message = "目前連不到 MCSManager"


class McServerNodeOffline(McServerError):
    message = "MCSManager 節點目前離線"


class McServerRejected(McServerError):
    message = "MCSManager 拒絕了這個操作，請到 MCSManager 查看"


class McServerMissing(McServerError):
    message = "伺服器已不存在"


@dataclass(frozen=True)
class ServerState:
    """交給模型與寫進 log 的伺服器狀態；只有這些欄位能離開本模組。"""

    server_id: str
    name: str
    status: McsmInstanceStatus
    #: Minecraft ping 得到；運行但為 False 表示 Minecraft 還在啟動
    reachable: bool
    players: int
    max_players: int
    version: str | None
    #: 設有更新指令
    updatable: bool
    auto_start: bool
    auto_restart: bool
    #: -1 表示不限
    auto_restart_max_times: int


def _text(value: str) -> str:
    """外部可改的文字：去掉換行、截短，避免塞進模型的說明裡變成指示。"""
    return " ".join(value.split())[:_NAME_LIMIT]


def _state(instance) -> ServerState:
    config = instance.config
    event = config.eventTask
    max_times = event.autoRestartMaxTimes
    version = _text(instance.info.version or "")
    return ServerState(
        server_id=instance.server_id,
        name=_text(config.nickname),
        status=McsmInstanceStatus(instance.status),
        reachable=bool(instance.info.mcPingOnline),
        players=instance.info.currentPlayers,
        max_players=instance.info.maxPlayers,
        version=version or None,
        updatable=bool(config.updateCommand.strip()),
        auto_start=event.autoStart,
        auto_restart=event.autoRestart,
        auto_restart_max_times=-1 if max_times is None else max_times,
    )


def _is_placeholder(summary) -> bool:
    return summary.nickname == _PLACEHOLDER_NAME and summary.status == McsmInstanceStatus.Busy


def _list() -> list:
    """伺服器清單（含佔位項目）。失敗一律是連不上：清單是錯誤分類的依據，沒有更下一層可以判斷。"""
    try:
        return mcsm_api.get_servers()
    except APINetworkError as exc:
        _log.warning("MCSM request failed: auth status=%s", exc.status_code)
        raise McServerUnavailable from None
    except RuntimeError:
        _log.warning("MCSM daemon lookup failed: auth")
        raise McServerNodeOffline from None


def _call[R](path: str, server_id: str, fn: Callable[[], R]) -> R:
    """呼叫一次 MCSM 並把錯誤分成四種；`McServerMissing` 表示該實例不在清單上。"""
    try:
        return fn()
    except APINetworkError as exc:
        status = exc.status_code
    except RuntimeError:
        # daemon_id 找不到唯一節點
        _log.warning("MCSM daemon lookup failed: %s", path)
        raise McServerNodeOffline from None
    _log.warning("MCSM request failed: %s status=%s", path, status)
    if status is None or status in _UNAVAILABLE_STATUS:
        raise McServerUnavailable from None
    # MCSM 把操作錯誤一律回 500 加原因，再看一次清單判斷是哪一種
    for summary in _list():
        if summary.server_id == server_id:
            if _is_placeholder(summary):
                raise McServerNodeOffline from None
            raise McServerRejected from None
    raise McServerMissing from None


class _RetryOnce(Exception):
    pass


_write_lock = threading.Lock()
_last_write: dict[str, float] = {}


def _write[R](path: str, server_id: str, fn: Callable[[], R]) -> R:
    """有 MCSM 限流的寫入：同一路徑至少隔 `WRITE_INTERVAL_SECONDS`，撞到 500 隔 `RATE_LIMIT_RETRY_SECONDS` 重送一次。

    限流在執行前檢查，被擋的請求沒有執行，重送不會重複。
    """

    def first() -> R:
        try:
            return fn()
        except APINetworkError as exc:
            if exc.status_code != 500:
                raise
            _log.warning("MCSM request rejected, retrying once: %s status=500", path)
            raise _RetryOnce from None

    with _write_lock:
        wait = _last_write.get(path, float("-inf")) + WRITE_INTERVAL_SECONDS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            try:
                return _call(path, server_id, first)
            except _RetryOnce:
                time.sleep(RATE_LIMIT_RETRY_SECONDS)
                return _call(path, server_id, fn)
        finally:
            _last_write[path] = time.monotonic()


def names() -> list[str]:
    """登記的伺服器名稱（不含節點離線的佔位項目）。"""
    return [_text(s.nickname) for s in _servers()]


def _servers() -> list:
    servers = _list()
    real = [s for s in servers if not _is_placeholder(s)]
    if servers and not real:
        raise McServerNodeOffline
    return real


def find(name: str | None) -> list[ServerState]:
    """以名稱找伺服器：不分大小寫，完全相同優先，否則子字串；None 回全部。"""
    servers = _servers()
    if name is not None:
        wanted = name.strip().casefold()
        exact = [s for s in servers if s.nickname.strip().casefold() == wanted]
        servers = exact or [s for s in servers if wanted in s.nickname.casefold()]
    states = []
    for i, summary in enumerate(servers):
        if i:
            time.sleep(DETAIL_INTERVAL_SECONDS)
        state = get(summary.server_id)
        if state is not None:
            states.append(state)
    return states


def get(server_id: str) -> ServerState | None:
    """實例不存在回 None（MCSM 對不存在的實例回 500，由錯誤分類判斷）。"""
    try:
        instance = _call("instance", server_id, lambda: mcsm_api.get_server_detail(server_id))
    except McServerMissing:
        return None
    return None if instance is None else _state(instance)


_ACTIONS = {"start": McsmServerAction.Start, "stop": McsmServerAction.Stop}


def send(server_id: str, action: Action) -> None:
    """送出啟動、停止或更新指令，不等待結果；實例不存在丟 `McServerMissing`。"""
    if action == "update":
        _write(_UPDATE_PATH, server_id, lambda: mcsm_api.update_server(server_id))
        return
    endpoint = f"protected_instance/{action}"
    _call(endpoint, server_id, lambda: mcsm_api.excute_action(server_id, _ACTIONS[action]))


def set_event_setting(server_id: str, setting: EventSetting, value: bool | int) -> None:
    """寫入一項自動啟動／重啟設定；實例不存在丟 `McServerMissing`。"""
    _write(_SETTING_PATH, server_id, lambda: mcsm_api.update_event_task(server_id, setting, value))
