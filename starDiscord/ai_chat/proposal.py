"""用對話改設定的提案框架：tool 經 `propose` 把變更項目加進提案，`pipeline` 把提案貼在回覆上，
發話者按「確認」後由 `ProposalView` 逐項重檢權限並套用。

失效以貼出時起算的截止時間判斷，不用 View 的 timeout：py-cord 每次有人按按鈕（包含被擋下的其他成員）
都會重新計時，旁人一直按就永遠不會失效。
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar, Literal, assert_never

import discord

from sentry_bootstrap import ai_entry
from starDiscord.checks import is_mcserver_operator
from starDiscord.setting_changes.errors import SettingConflict, SettingError, SettingExists
from starDiscord.uiElement.base_view import BaseView
from starlib.ai_chat import proposals
from starlib.notify_fields import parse_key

from . import off_loop

if TYPE_CHECKING:
    from pydantic_ai import RunContext

    from .deps import ChatDeps

_log = logging.getLogger(__name__)

type Permission = Literal["manage_channels", "manage_guild", "mcserver_operator"]

#: 提案貼出後多久失效（秒），點擊不延長
EXPIRE_SECONDS = 300
#: 一則提案的項目上限；再多的話每項在 embed 裡會短到看不出改了什麼
MAX_ITEMS = 20
#: Discord embed description 的字數上限
_EMBED_LIMIT = 4096

PERMISSION_NAMES: dict[Permission, str] = {
    "manage_guild": "Manage Server",
    "manage_channels": "Manage Channels",
    "mcserver_operator": "Manage Channels 或 bot 擁有者",
}

NONE_MARK = "（無）"
DELETE_MARK = "🗑 刪除"
ADDED = "已加入提案，等待發話者確認"
REPLACED = "已更新提案中的這一項"
ONLY_PROPOSER = "只有提出的人能確認"
PERMISSION_DENIED = "權限不足"
APPLY_FAILED = "套用失敗"
TOO_MANY = f"一則提案最多 {MAX_ITEMS} 項，這項沒有加入；請告訴發話者確認目前的提案後再分次提出"
RESULT_OK = "ok"
APPLYING = "套用中…"
APPLIED = "已套用"


@dataclass(frozen=True, kw_only=True)
class ChangeItem(ABC):
    """提案裡的一項變更。子類別是 frozen dataclass，建立時就帶著提案當下讀到的 original，`apply` 用它做條件式寫入。

    `key` 識別「同一個設定」：同一輪對話再提出同 key 的項目時，取代先前那項。
    """

    key: str
    label: str
    #: None 表示新增
    before: str | None
    #: None 表示刪除
    after: str | None
    #: 不擋套用的提醒，例如 bot 缺權限的影響
    notes: tuple[str, ...] = ()
    permission: Permission
    #: 必須先成功的前一項的 key；那項失敗或沒套用時，這項不執行
    after_key: str | None = None
    #: 耗時的項目：排在其他項目之後逐項套用，每完成一項就把結果寫回訊息
    slow: ClassVar[bool] = False

    @abstractmethod
    async def apply(self, guild: discord.Guild) -> str | None:
        """套用變更；成功回傳附註文字或 None，失敗一律丟 `SettingError` 系列。"""

    @abstractmethod
    def render_current(self, current: dict[str, Any] | None) -> str:
        """衝突時顯示目前的值；`current` 來自 `SettingConflict`／`SettingExists`，None 表示已不存在。"""


def permission_denied(permission: Permission) -> str:
    return f"發話者沒有 {PERMISSION_NAMES[permission]} 權限，不能提出這項變更"


async def has_permission(bot: discord.Bot, member: discord.Member | None, permission: Permission) -> bool:
    """提案、套用與 tool 的事前檢查都經這裡。"""
    if member is None:
        return False
    # Discord 權限一律看伺服器層級：在某頻道有權限、伺服器層級沒有時不算
    match permission:
        case "manage_channels":
            return member.guild_permissions.manage_channels
        case "manage_guild":
            return member.guild_permissions.manage_guild
        case "mcserver_operator":
            return await is_mcserver_operator(bot, member)
        case _:
            assert_never(permission)


async def propose(ctx: RunContext[ChatDeps], item: ChangeItem) -> str:
    """tool 一律經這裡加入提案；回傳給模型的文字。"""
    deps = ctx.deps
    if not await has_permission(deps.bot, deps.speaker, item.permission):
        return permission_denied(item.permission)
    for i, existing in enumerate(deps.proposal):
        if existing.key == item.key:
            deps.proposal[i] = item
            return REPLACED
    if len(deps.proposal) >= MAX_ITEMS:
        return TOO_MANY
    deps.proposal.append(item)
    return ADDED


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _item_block(item: ChangeItem, limit: int, prefix: str, extra: tuple[str, ...]) -> str:
    before = NONE_MARK if item.before is None else _clip(item.before, limit)
    if item.after is None:
        line = f"{DELETE_MARK} {item.label}：{before}"
    else:
        line = f"{item.label}：{before} → {_clip(item.after, limit)}"
    return "\n".join([prefix + line, *(f"-# {_clip(note, limit)}" for note in (*item.notes, *extra))])


def _description(rows: list[tuple[ChangeItem, str, tuple[str, ...]]]) -> str:
    """整則超過 embed 上限時，所有項目的舊值、新值與附註一起縮短，每一項都保留。"""
    limit = _EMBED_LIMIT
    while True:
        text = "\n".join(_item_block(item, limit, prefix, extra) for item, prefix, extra in rows)
        if len(text) <= _EMBED_LIMIT or limit <= 8:
            return text[:_EMBED_LIMIT]
        limit = limit * 4 // 5


def proposal_embed(items: list[ChangeItem], status: str = "請在 5 分鐘內按「確認」套用") -> discord.Embed:
    """提案的 embed：每項一行「設定項目：舊值 → 新值」，`status` 放在 footer。"""
    embed = discord.Embed(
        title="設定變更提案",
        description=_description([(item, "", ()) for item in items]),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=status)
    return embed


type Result = tuple[bool, str | None]


def _result_row(item: ChangeItem, result: Result | None) -> tuple[ChangeItem, str, tuple[str, ...]]:
    if result is None:
        return item, "⏳ 套用中 ", ()
    ok, text = result
    return item, "✅ " if ok else "❌ ", (text,) if text else ()


def _result_embed(items: list[ChangeItem], results: list[Result | None], status: str = APPLIED) -> discord.Embed:
    """套用結果，`results` 與 `items` 逐項對應；None 是還沒有結果的項目，標「⏳ 套用中」。"""
    rows = [_result_row(item, result) for item, result in zip(items, results, strict=True)]
    embed = discord.Embed(title="設定變更提案", description=_description(rows), color=discord.Color.green())
    embed.set_footer(text=status)
    return embed


def _kind_name(key: str) -> str:
    try:
        return parse_key(key).name
    except KeyError:
        return key


def item_record(item: ChangeItem, result: str | None = None) -> dict[str, Any]:
    """`ai_proposal.items` 的一項。"""
    return {"key": item.key, "label": item.label, "before": item.before, "after": item.after, "result": result}


class ProposalView(BaseView):
    """提案的確認／取消按鈕；只有發話者能按，貼出 5 分鐘後失效。"""

    def __init__(self, *, bot: discord.Bot, user_id: int, guild: discord.Guild, items: list[ChangeItem]):
        super().__init__(timeout=None)
        self.bot = bot
        self.user_id = user_id
        self.guild = guild
        self.items = items
        self.deadline = monotonic() + EXPIRE_SECONDS
        # 第一個決定（確認、取消、失效）在任何 await 之前設定，之後的點擊與計時都不再處理
        self.decided = False
        self._posting: asyncio.Event | None = None
        self._expiry = asyncio.get_running_loop().create_task(self._expire_at_deadline())

    async def post(self, send: Callable[[], Awaitable[discord.Message]], channel_id: int) -> discord.Message:
        """送出提案訊息並寫一筆 `pending`。按鈕可能在寫入完成前就被按下，寫最終狀態時會等這裡結束。"""
        self._posting = asyncio.Event()
        try:
            self.message = await send()
            try:
                records = [item_record(item) for item in self.items]
                await off_loop(
                    proposals.record_pending, self.guild.id, channel_id, self.user_id, self.message.id, records
                )
            except Exception:
                # 紀錄失敗不影響提案本身；之後更新時找不到列只是沒有寫入
                _log.exception("ai_proposal insert failed")
            return self.message
        finally:
            self._posting.set()

    @ai_entry
    async def _expire_at_deadline(self) -> None:
        await asyncio.sleep(max(self.deadline - monotonic(), 0))
        await self.on_timeout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user is not None and interaction.user.id == self.user_id

    async def on_check_failure(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(ONLY_PROPOSER, ephemeral=True)

    def _finish(self) -> None:
        self.decided = True
        self.disable_all_items()
        self.stop()
        if not self._expiry.done() and self._expiry is not asyncio.current_task():
            self._expiry.cancel()

    async def _record(self, status: proposals.ProposalStatus, items: list[dict[str, Any]] | None = None) -> None:
        if self._posting is not None:
            await self._posting.wait()
        if self.message is None:
            return
        try:
            await off_loop(proposals.finish, self.message.id, status, items)
        except Exception:
            _log.exception("ai_proposal update failed")

    async def _show(self, embed: discord.Embed) -> None:
        """把狀態寫回提案訊息。訊息被刪或沒權限時只記 log，提案紀錄照樣要更新。"""
        if self.message is None:
            return
        try:
            await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
            _log.warning("proposal message edit failed", exc_info=True)

    async def _already_decided(self, interaction: discord.Interaction) -> bool:
        if self.decided:
            await interaction.response.send_message("這個提案已經處理過了", ephemeral=True)
            return True
        if monotonic() >= self.deadline:
            self._finish()
            await interaction.response.edit_message(embed=proposal_embed(self.items, "已失效"), view=self)
            await self._record("expired")
            return True
        return False

    @discord.ui.button(label="確認", style=discord.ButtonStyle.success)
    @ai_entry
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction) -> None:
        if await self._already_decided(interaction):
            return
        self._finish()
        # 套用可能超過 Discord 的 3 秒回應期限（YouTube push 訂閱最長約 70 秒），先回「套用中」，結果之後再寫回
        await interaction.response.edit_message(embed=proposal_embed(self.items, APPLYING), view=self)
        results: dict[str, Result] = {}
        for item in self.items:
            if not item.slow:
                results[item.key] = await self._apply(item, results)
        slow = [item for item in self.items if item.slow]
        if slow:
            # 耗時項目（例如等 Minecraft 伺服器開好）可能要好幾分鐘，先讓成員看到其他項目的結果
            await self._show(_result_embed(self.items, self._in_order(results), APPLYING))
            for item in slow:
                results[item.key] = await self._apply(item, results)
                await self._show(
                    _result_embed(self.items, self._in_order(results), APPLIED if item is slow[-1] else APPLYING)
                )
        else:
            await self._show(_result_embed(self.items, self._in_order(results)))
        records = [
            item_record(item, RESULT_OK if results[item.key][0] else results[item.key][1]) for item in self.items
        ]
        await self._record("applied", records)

    def _in_order(self, results: dict[str, Result]) -> list[Result | None]:
        return [results.get(item.key) for item in self.items]

    def _unfinished_prerequisite(self, item: ChangeItem, results: dict[str, Result]) -> str | None:
        """前後相依只由這裡判斷，`apply` 不從外部狀態推論前一項的成敗。"""
        if item.after_key is None:
            return None
        done = results.get(item.after_key)
        if done is not None and done[0]:
            return None
        before = next((i for i in self.items if i.key == item.after_key), None)
        what = item.after_key if before is None else f"{before.label}：{before.after}"
        return f"前一項（{what}）沒有完成，這項沒有執行"

    async def _apply(self, item: ChangeItem, results: dict[str, Result]) -> Result:
        """回傳（是否成功、成功的附註或失敗原因）。"""
        if (blocked := self._unfinished_prerequisite(item, results)) is not None:
            return False, blocked
        # 確認時重新取成員：不在伺服器視為無權限
        if not await has_permission(self.bot, self.guild.get_member(self.user_id), item.permission):
            return False, PERMISSION_DENIED
        try:
            return True, await item.apply(self.guild)
        except (SettingConflict, SettingExists) as exc:
            # 提案當下就已存在的情況由各 tool 擋下，確認時遇到的都是提案後才被改的
            reason = f"設定已被變更，目前：{item.render_current(exc.current)}"
            if isinstance(exc, SettingExists) and exc.existing:
                reason += f"；已存在：{'、'.join(_kind_name(k) for k in exc.existing)}"
            return False, reason
        except SettingError as exc:
            return False, exc.reason
        except Exception as exc:
            # error 等級由 Sentry 的 LoggingIntegration 回報；給使用者的文字不帶例外內容
            _log.error("proposal item apply failed: %s", item.key, exc_info=exc)
            return False, APPLY_FAILED

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    @ai_entry
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction) -> None:
        if await self._already_decided(interaction):
            return
        self._finish()
        await interaction.response.edit_message(embed=proposal_embed(self.items, "已取消"), view=self)
        await self._record("cancelled")

    async def on_timeout(self) -> None:
        if self.decided:
            return
        self._finish()
        await self._show(proposal_embed(self.items, "已失效"))
        await self._record("expired")
