"""用對話查 Minecraft 伺服器狀態，有權限的人提出啟動、停止、更新與自動啟動／重啟設定。只在 `mcserver_guilds` 的伺服器提供。

MCSM 一律經 `starlib.mcserver`、放在 `run_mcsm` 的 thread 呼叫，每次只佔 worker 一個 HTTP 請求；
等伺服器到達目標狀態在 async 層輪詢，bot 關機時只等最久一次請求。
"""

from __future__ import annotations

import asyncio
import logging
from abc import abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any, ClassVar, Literal

import discord
from pydantic_ai import RunContext, Tool
from pydantic_ai.tools import ToolDefinition

from starDiscord.setting_changes import run_mcsm
from starDiscord.setting_changes.errors import SettingConflict, SettingError
from starlib import mcserver, runtime
from starlib.database import APIType, McsmInstanceStatus
from starlib.instance import mcserver_guilds
from starlib.mcserver import Action, EventSetting, Found, McServerError, McServerMissing, ServerState

from ..deps import ChatDeps
from ..proposal import ChangeItem, Permission, has_permission, permission_denied, propose

_log = logging.getLogger(__name__)

#: 查狀態整體（含在 executor 排隊）的期限；逾時回「目前連不到 MCSManager」，thread 裡的請求自己結束
FIND_DEADLINE_SECONDS = 30
#: 啟動、停止送出後等到目標狀態的期限，從送出指令起算
ACTION_DEADLINE_SECONDS = 200
#: 更新送出後等更新流程結束的期限，從送出指令起算
UPDATE_DEADLINE_SECONDS = 800
POLL_INTERVAL_SECONDS = 10
#: 更新送出、請求回來之後觀察是否進入 Busy 的期限與間隔：MCSM 的更新請求立刻回成功，前置檢查失敗不會回報。
#: 從請求回來起算：送出時在限流與排隊上花掉的時間不能吃掉觀察窗
UPDATE_START_SECONDS = 15
UPDATE_START_INTERVAL = 1

_ACTION_NAMES: dict[Action, str] = {"start": "啟動", "stop": "停止", "update": "更新"}
#: 動作完成後的狀態
_END_STATUS: dict[Action, McsmInstanceStatus] = {
    "start": McsmInstanceStatus.Running,
    "stop": McsmInstanceStatus.Stopped,
    "update": McsmInstanceStatus.Stopped,
}
#: 送出失敗後重讀到這些狀態，表示指令其實已經送到（請求逾時被自動重送、第二次被拒）
_ALREADY_SENT: dict[Action, frozenset[McsmInstanceStatus]] = {
    "start": frozenset({McsmInstanceStatus.Starting, McsmInstanceStatus.Running}),
    "stop": frozenset({McsmInstanceStatus.Stopping, McsmInstanceStatus.Stopped}),
    "update": frozenset(),
}

UNAVAILABLE = mcserver.McServerUnavailable.message
NOT_UPDATABLE = "這台伺服器沒有設定更新指令"
UPDATE_FINISHED = "更新流程已結束，結果請查看 MCSManager 終端輸出"
UPDATE_NOT_STARTED = "更新沒有開始，請到 MCSManager 查看"
UPDATE_UNFINISHED = "更新仍未結束，請到 MCSManager 確認進度"
ACTION_UNCONFIRMED = "尚未確認完成，請查看伺服器狀態"
NOT_EFFECTIVE = "設定沒有生效"
MAX_TIMES_RANGE = "自動重啟次數上限只能是 -1（不限）或 1～100；要關掉自動重啟請改自動重啟開關"
MAX_TIMES_IDLE = "自動重啟目前關閉，這個上限不會生效"

_SETTING_LABELS: dict[EventSetting, str] = {
    "autoStart": "自動啟動",
    "autoRestart": "自動重啟",
    "autoRestartMaxTimes": "自動重啟次數上限",
}


#: 提供 Minecraft 伺服器查詢與操作的伺服器（`mcserver_guilds`）才附上
MCSERVER_RULES = "\n".join(
    [
        "# Minecraft 伺服器",
        "",
        "- 被問到伺服器開了沒、有誰在線時，一律呼叫 query_mcserver_status 重新查詢，不要沿用對話紀錄裡的狀態。",
        "- 狀態是「啟動中」時（包含程序已在執行、Minecraft 還連不上），告訴對方還在啟動，不要說已經開好。",
        "- 只能查這裡登記的伺服器；被要求查某個 IP 或沒登記的伺服器時，說明只能查已登記的伺服器。",
        "- 啟動、停止、更新用 propose_mcserver_action 提出，要等提出的人按「確認」才會執行，不要說已經開好或關好。",
        "- 同一台要做多件事時（例如更新完再開），依成員要的順序逐一呼叫，每件一個呼叫。",
        "- 自動啟動、自動重啟與自動重啟次數上限用 propose_mcserver_settings 提出；"
        "其他實例設定（啟動指令、停止指令、工作目錄、環境變數、RCON 等）不能用對話改，被要求時直接說明，不要提出。",
    ]
)
#: 其他伺服器附上這一句，模型被問到時照實說，不猜狀態
NO_MCSERVER_RULE = (
    "# Minecraft 伺服器\n\n- 這裡沒有提供 Minecraft 伺服器的查詢與操作；被問到時照實說，不要猜或編造任何伺服器狀態。"
)


def serves_mcserver(guild_id: int) -> bool:
    return guild_id in mcserver_guilds and runtime.is_configured(APIType.MCSMANAGER)


async def _only_mcserver_guilds(ctx: RunContext[ChatDeps], tool_def: ToolDefinition) -> ToolDefinition | None:
    # 其他伺服器的請求裡沒有這些 tool，模型無從查詢或編造
    return tool_def if serves_mcserver(ctx.deps.guild.id) else None


def _error_text(exc: McServerError, server: str | None) -> str:
    if isinstance(exc, McServerMissing):
        return f"找不到名稱是「{server}」的伺服器"
    return exc.message


def _show_setting(setting: EventSetting, value: bool | int) -> str:
    if setting != "autoRestartMaxTimes":
        return "開啟" if value else "關閉"
    if value == -1:
        return "不限"
    if value == 0:
        return "不自動重啟"
    return f"{value} 次"


async def _find(server: str | None) -> tuple[Found, list[str]]:
    """符合的伺服器；沒有符合時一併回傳可查的名稱。"""
    async with asyncio.timeout(FIND_DEADLINE_SECONDS):
        states = await run_mcsm(mcserver.find, server)
        names = [] if states else await run_mcsm(mcserver.names)
    return states, names


def _no_match(server: str | None, names: list[str]) -> str:
    if not names:
        return "這裡沒有登記任何 Minecraft 伺服器"
    return f"沒有名稱符合「{server}」的伺服器，可以查的伺服器：{'、'.join(names)}"


async def query_mcserver_status(
    ctx: RunContext[ChatDeps], server: str | None
) -> list[ServerState] | dict[str, list[ServerState] | list[str]] | str:
    """查詢這裡登記的 Minecraft 伺服器目前的狀態、在線人數、版本與自動啟動／重啟設定。每次被問都要重新查，不要沿用之前的結果。
    只能查登記的伺服器，不能查任意 IP 或位址。

    回傳每台伺服器一筆：status 是 -1 忙碌中、0 離線、1 停止中、2 啟動中、3 運行；status 是 3 但 reachable 為 false
    表示程序在跑、Minecraft 還在啟動，要說還在啟動中。players／max_players 是在線人數與上限。
    auto_restart_max_times 是自動重啟次數上限，-1 為不限、0 為不自動重啟。
    有幾台這次沒查到時，回傳 servers（查到的）與 unavailable（沒查到的名稱），要照實說哪幾台沒查到。

    Args:
        server: 伺服器名稱，照成員說的填；成員沒指定就給 None，回傳全部伺服器。
    """
    try:
        states, names = await _find(server)
    except TimeoutError:
        return UNAVAILABLE
    except McServerError as exc:
        return _error_text(exc, server)
    if not states:
        return _no_match(server, names)
    if states.unavailable:
        return {"servers": list(states), "unavailable": states.unavailable}
    return list(states)


_server_locks: dict[str, asyncio.Lock] = {}


def _server_lock(server_id: str) -> asyncio.Lock:
    """同一台伺服器的啟停與更新一次一個：兩則提案同時確認時，後者等前者做完再重讀。只管 bot 自己的提案。"""
    return _server_locks.setdefault(server_id, asyncio.Lock())


async def wait_for(
    server_id: str, done: Callable[[ServerState], bool], deadline: float, interval: float
) -> ServerState | None:
    """每隔 `interval` 秒查一次，直到 `done`；到 `monotonic()` 的 `deadline` 仍不符合回 None。

    單次查詢失敗只記 log：MCSM 偶爾查不到不代表操作失敗。
    """
    while (remaining := deadline - monotonic()) > 0:
        await asyncio.sleep(min(interval, remaining))
        try:
            state = await run_mcsm(mcserver.get, server_id)
        except McServerError as exc:
            _log.info("MCSM poll failed while waiting: %s", type(exc).__name__)
            continue
        if state is not None and done(state):
            return state
    return None


def _conflict(state: ServerState | None) -> SettingConflict:
    return SettingConflict(None if state is None else {"status": str(state.status)})


@dataclass(frozen=True, kw_only=True)
class _McsmItem(ChangeItem):
    """MCSM 上的變更：MCSM 例外一律轉成提案框架的錯誤。子類別只實作 `_apply`。"""

    server_id: str
    permission: Permission = "mcserver_operator"

    async def apply(self, guild: discord.Guild) -> str | None:
        try:
            return await self._apply()
        except McServerMissing:
            raise SettingConflict(None) from None
        except McServerError as exc:
            raise SettingError("invalid_request", None, exc.message) from None

    @abstractmethod
    async def _apply(self) -> str | None: ...


@dataclass(frozen=True, kw_only=True)
class McServerChange(_McsmItem):
    action: Action
    #: 提案當下預期套用時的狀態：同一台前一個動作的結束狀態，或提案時的狀態
    expected: McsmInstanceStatus
    slow: ClassVar[bool] = True

    async def apply(self, guild: discord.Guild) -> str | None:
        # 同一台的啟停與更新一次一項；設定項目不拿這把 lock，衝突由逐欄比對 original 判斷，不必等最多 800 秒的更新
        async with _server_lock(self.server_id):
            return await super().apply(guild)

    async def _apply(self) -> str | None:
        state = await run_mcsm(mcserver.get, self.server_id)
        if state is None or state.status != self.expected:
            raise _conflict(state)
        if self.action == "update" and not state.updatable:
            raise SettingError("invalid_request", None, NOT_UPDATABLE)

        sent_at = monotonic()
        try:
            await run_mcsm(mcserver.send, self.server_id, self.action)
        except McServerError:
            # 包含 McServerMissing：節點回應慢時清單也可能暫時缺這台
            again = await run_mcsm(mcserver.get, self.server_id)
            if again is None or again.status not in _ALREADY_SENT[self.action]:
                raise

        if self.action == "update":
            return await self._wait_update(sent_at, monotonic())
        target = _END_STATUS[self.action]
        reached = await wait_for(
            self.server_id, lambda s: s.status == target, sent_at + ACTION_DEADLINE_SECONDS, POLL_INTERVAL_SECONDS
        )
        if reached is None:
            raise SettingError("invalid_request", None, ACTION_UNCONFIRMED)
        return None

    async def _wait_update(self, sent_at: float, returned_at: float) -> str:
        def busy(s: ServerState) -> bool:
            return s.status == McsmInstanceStatus.Busy

        started = await wait_for(self.server_id, busy, returned_at + UPDATE_START_SECONDS, UPDATE_START_INTERVAL)
        if started is None:
            state = await run_mcsm(mcserver.get, self.server_id)
            if state is not None and state.status == McsmInstanceStatus.Stopped:
                raise SettingError("invalid_request", None, UPDATE_NOT_STARTED)
            if state is None or not busy(state):
                raise _conflict(state)
            # 觀察窗裡沒查到、重讀時已在更新：當作已經開始
        finished = await wait_for(
            self.server_id, lambda s: not busy(s), sent_at + UPDATE_DEADLINE_SECONDS, POLL_INTERVAL_SECONDS
        )
        if finished is None:
            raise SettingError("invalid_request", None, UPDATE_UNFINISHED)
        # MCSM 更新結束一律回到停止，分不出成敗
        return UPDATE_FINISHED

    def render_current(self, current: dict[str, Any] | None) -> str:
        return "伺服器已不存在" if current is None else current["status"]


async def _resolve_one(server: str) -> ServerState | str:
    """名稱對到唯一一台時回它的狀態，否則回給模型的說明。"""
    try:
        states, names = await _find(server)
    except TimeoutError:
        return UNAVAILABLE
    except McServerError as exc:
        return _error_text(exc, server)
    if not states:
        return _no_match(server, names)
    if len(states) > 1:
        return f"名稱「{server}」對到好幾台伺服器，請發話者從這些選一台：{'、'.join(s.name for s in states)}"
    return states[0]


def _refuse(action: Action, expected: McsmInstanceStatus, state: ServerState) -> str | None:
    """動作在預期狀態下做不了的原因。"""
    if action == "stop":
        if expected == McsmInstanceStatus.Running:
            return None
        if expected == McsmInstanceStatus.Stopped:
            return "這台伺服器已經是離線，不需要停止"
        return f"這台伺服器目前是{expected}，只有運行時能停止"
    if expected != McsmInstanceStatus.Stopped:
        if action == "start" and expected == McsmInstanceStatus.Running:
            return "這台伺服器已經在運行，不需要啟動"
        if action == "update":
            return f"只有停止時能更新，這台伺服器目前是{expected}"
        return f"這台伺服器目前是{expected}，只有離線時能啟動"
    if action == "update" and not state.updatable:
        return NOT_UPDATABLE
    return None


async def propose_mcserver_action(
    ctx: RunContext[ChatDeps], server: str, action: Literal["start", "stop", "update"]
) -> str:
    """提出啟動、停止或更新一台 Minecraft 伺服器，要等發話者按「確認」才會執行。不用先查詢狀態。
    同一台要做多件事時（例如更新完再啟動），依成員要的順序一件一個呼叫，前一件沒完成後面的不會執行。

    Args:
        server: 伺服器名稱，照成員說的填。
        action: start 啟動、stop 停止、update 更新（執行伺服器設定好的更新指令，只有停止時能更新）。
    """
    deps = ctx.deps
    # 沒權限就不查 MCSM；`propose` 仍會再檢查一次
    if not await has_permission(deps.bot, deps.speaker, "mcserver_operator"):
        return permission_denied("mcserver_operator")
    state = await _resolve_one(server)
    if isinstance(state, str):
        return state

    key = f"mcserver:{state.server_id}:{action}"
    queued = [i for i in deps.proposal if isinstance(i, McServerChange) and i.server_id == state.server_id]
    if any(i.key == key for i in queued):
        return f"這台伺服器的{_ACTION_NAMES[action]}已在提案中"
    expected = _END_STATUS[queued[-1].action] if queued else state.status
    if (reason := _refuse(action, expected, state)) is not None:
        return reason

    item = McServerChange(
        key=key,
        label=f"Minecraft 伺服器 {state.name}",
        before=str(expected),
        after="更新" if action == "update" else str(_END_STATUS[action]),
        after_key=queued[-1].key if queued else None,
        server_id=state.server_id,
        action=action,
        expected=expected,
    )
    return await propose(ctx, item)


@dataclass(frozen=True, kw_only=True)
class McSettingChange(_McsmItem):
    setting: EventSetting
    value: bool | int
    original: bool | int

    async def _apply(self) -> None:
        state = await run_mcsm(mcserver.get, self.server_id)
        if state is None:
            raise SettingConflict(None)
        if (current := state.event_setting(self.setting)) != self.original:
            raise SettingConflict({self.setting: current})
        await run_mcsm(mcserver.set_event_setting, self.server_id, self.setting, self.value)
        state = await run_mcsm(mcserver.get, self.server_id)
        if state is None:
            raise SettingConflict(None)
        if state.event_setting(self.setting) != self.value:
            raise SettingError("invalid_request", None, NOT_EFFECTIVE)

    def render_current(self, current: dict[str, Any] | None) -> str:
        return "伺服器已不存在" if current is None else _show_setting(self.setting, current[self.setting])


def _proposed_restart(proposal: list[ChangeItem], state: ServerState) -> bool:
    """這台的自動重啟：同一則提案稍早提出過的值優先，否則是目前的值。"""
    key = f"mcserver:{state.server_id}:autoRestart"
    proposed = [i.value for i in proposal if isinstance(i, McSettingChange) and i.key == key]
    return bool(proposed[-1]) if proposed else state.auto_restart


async def propose_mcserver_settings(
    ctx: RunContext[ChatDeps],
    server: str,
    auto_start: bool | None,
    auto_restart: bool | None,
    auto_restart_max_times: int | None,
) -> str:
    """提出修改一台 Minecraft 伺服器的自動啟動、自動重啟設定，要等發話者按「確認」才會生效。只填要改的項目，其他給 None。
    其他實例設定（啟動指令、停止指令、工作目錄、環境變數、RCON 等）不能用對話改。

    Args:
        server: 伺服器名稱，照成員說的填。
        auto_start: MCSManager 節點啟動時是否自動開啟這台伺服器。
        auto_restart: 伺服器意外關閉時是否自動重啟。
        auto_restart_max_times: 從上次手動啟動以來最多自動重啟幾次，-1 為不限，否則 1～100。
    """
    deps = ctx.deps
    if not await has_permission(deps.bot, deps.speaker, "mcserver_operator"):
        return permission_denied("mcserver_operator")
    given: dict[EventSetting, bool | int | None] = {
        "autoStart": auto_start,
        "autoRestart": auto_restart,
        "autoRestartMaxTimes": auto_restart_max_times,
    }
    values = {k: v for k, v in given.items() if v is not None}
    if not values:
        return "沒有指定要改的設定"
    max_times = values.get("autoRestartMaxTimes")
    if max_times is not None and not (max_times == -1 or 1 <= max_times <= 100):
        return MAX_TIMES_RANGE
    state = await _resolve_one(server)
    if isinstance(state, str):
        return state

    changes = {k: v for k, v in values.items() if state.event_setting(k) != v}
    if not changes:
        return "指定的值與目前的設定相同，不需要修改"
    restart_on = bool(values.get("autoRestart", _proposed_restart(deps.proposal, state)))
    replies = []
    for setting, value in changes.items():
        original = state.event_setting(setting)
        idle = setting == "autoRestartMaxTimes" and not restart_on
        item = McSettingChange(
            key=f"mcserver:{state.server_id}:{setting}",
            label=f"Minecraft 伺服器 {state.name}：{_SETTING_LABELS[setting]}",
            before=_show_setting(setting, original),
            after=_show_setting(setting, value),
            notes=(MAX_TIMES_IDLE,) if idle else (),
            server_id=state.server_id,
            setting=setting,
            value=value,
            original=original,
        )
        replies.append(await propose(ctx, item))
    # 各項權限相同，回覆通常只有一種
    return "；".join(dict.fromkeys(replies))


TOOLS: list[Tool[ChatDeps]] = [
    Tool(query_mcserver_status, takes_ctx=True, prepare=_only_mcserver_guilds),
    # sequential：同一回應裡的「更新」「啟動」依模型發出的順序逐一加入，後一個才看得到前一個的結束狀態
    Tool(propose_mcserver_action, takes_ctx=True, prepare=_only_mcserver_guilds, sequential=True),
    Tool(propose_mcserver_settings, takes_ctx=True, prepare=_only_mcserver_guilds),
]
