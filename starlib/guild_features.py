"""伺服器功能設定（任務卡 A-02）：某伺服器有沒有開某項功能、設了哪些 ID 與文字。

設定在 `guilds` schema 的 8 張表，一列代表一個伺服器啟用一項功能；`load()` 整批讀進記憶體，之後的查詢不連資料庫
（關鍵字防制每則訊息都會呼叫）。沒有設定的伺服器查詢得到 `None`（名單類為空 tuple），呼叫端據此關閉功能。

沒有熱重載，改設定列後重啟 bot。`load()` 可重複呼叫，整份快照一次替換，查詢不會讀到新舊混合的結果。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlmodel import Session, col, select

from . import instance
from .database.postgresql.models import (
    BirthdayMessageRow,
    InfoVpnRow,
    JailConfigRow,
    KeywordGuardRoleRow,
    KeywordGuardRow,
    NicknameRoleRow,
    RoleCountDefaultUserRow,
    RoleDividerRow,
)
from .runtime import StartupError
from .settings import get_settings

if TYPE_CHECKING:
    from .database.postgresql.client import SQLRepository

__all__ = [
    "Birthday",
    "JailConfig",
    "KeywordGuard",
    "NicknameRole",
    "birthdays",
    "describe",
    "info_vpn",
    "jail",
    "keyword_guard",
    "load",
    "nickname_role",
    "role_count_default",
    "role_divider",
]


@dataclass(frozen=True, slots=True)
class KeywordGuard:
    """`pattern` 與 `strict_pattern` 以 `re.IGNORECASE` 預先編譯；豁免與嚴格身分組互斥，同時有時豁免優先由呼叫端判斷。"""

    pattern: re.Pattern[str]
    strict_pattern: re.Pattern[str]
    exempt_role_ids: frozenset[int]
    strict_role_ids: frozenset[int]
    warning_text: str
    timeout_reason: str

    def violated_by(self, content: str, has_role: Callable[[int], object]) -> bool:
        """豁免身分組優先，其次嚴格身分組改用較寬的規則，其餘用基本規則。`has_role(role_id)` 回傳真值代表成員有該身分組。"""
        if any(has_role(role_id) for role_id in self.exempt_role_ids):
            return False
        strict = any(has_role(role_id) for role_id in self.strict_role_ids)
        return (self.strict_pattern if strict else self.pattern).search(content) is not None


@dataclass(frozen=True, slots=True)
class NicknameRole:
    """`pattern` 不加旗標：區分大小寫，以 `search` 比對。"""

    role_id: int
    pattern: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class JailConfig:
    role_id: int
    log_channel_id: int
    jail_channel_id: int


@dataclass(frozen=True, slots=True)
class Birthday:
    """每年重複的月日與時分（台灣時間，由排程器決定時區）；沒有年份。"""

    guild_id: int
    channel_id: int
    month: int
    day: int
    hour: int
    minute: int
    message: str


@dataclass(frozen=True, slots=True)
class _Snapshot:
    keyword_guards: dict[int, KeywordGuard]
    nickname_roles: dict[int, NicknameRole]
    role_dividers: dict[int, int]
    jails: dict[int, JailConfig]
    role_count_users: dict[int, tuple[int, ...]]
    birthdays: tuple[Birthday, ...]
    info_vpns: dict[int, str]


_EMPTY = _Snapshot({}, {}, {}, {}, {}, (), {})
# 整份替換，不原地修改：bot loop 讀、啟動與測試寫
_snapshot = _EMPTY
_lock = threading.Lock()


def load(db: SQLRepository) -> None:
    """從資料庫讀入全部設定。規則不是合法的正規表示式時拋 `StartupError`，指出伺服器與資料表，不靜默略過。"""
    global _snapshot
    with Session(db.engine) as session:
        guards = session.exec(select(KeywordGuardRow)).all()
        guard_roles = session.exec(select(KeywordGuardRoleRow)).all()
        nicknames = session.exec(select(NicknameRoleRow)).all()
        dividers = session.exec(select(RoleDividerRow)).all()
        jails = session.exec(select(JailConfigRow)).all()
        count_users = session.exec(
            select(RoleCountDefaultUserRow).order_by(
                col(RoleCountDefaultUserRow.guild_id), col(RoleCountDefaultUserRow.user_id)
            )
        ).all()
        birthday_rows = session.exec(select(BirthdayMessageRow).order_by(col(BirthdayMessageRow.guild_id))).all()
        vpns = session.exec(select(InfoVpnRow)).all()

    roles_by_guild: dict[int, list[KeywordGuardRoleRow]] = {}
    for role in guard_roles:
        roles_by_guild.setdefault(role.guild_id, []).append(role)
    users_by_guild: dict[int, list[int]] = {}
    for user in count_users:
        users_by_guild.setdefault(user.guild_id, []).append(user.user_id)

    snapshot = _Snapshot(
        keyword_guards={
            row.guild_id: KeywordGuard(
                pattern=_compile(row.guild_id, "keyword_guard", row.pattern, re.IGNORECASE),
                strict_pattern=_compile(row.guild_id, "keyword_guard", row.strict_pattern, re.IGNORECASE),
                exempt_role_ids=frozenset(
                    r.role_id for r in roles_by_guild.get(row.guild_id, ()) if r.mode == "exempt"
                ),
                strict_role_ids=frozenset(
                    r.role_id for r in roles_by_guild.get(row.guild_id, ()) if r.mode == "strict"
                ),
                warning_text=row.warning_text,
                timeout_reason=row.timeout_reason,
            )
            for row in guards
        },
        nickname_roles={
            row.guild_id: NicknameRole(row.role_id, _compile(row.guild_id, "nickname_role", row.pattern, 0))
            for row in nicknames
        },
        role_dividers={row.guild_id: row.role_id for row in dividers},
        jails={row.guild_id: JailConfig(row.role_id, row.log_channel_id, row.jail_channel_id) for row in jails},
        role_count_users={guild_id: tuple(users) for guild_id, users in users_by_guild.items()},
        birthdays=tuple(
            Birthday(row.guild_id, row.channel_id, row.month, row.day, row.hour, row.minute, row.message)
            for row in birthday_rows
        ),
        info_vpns={row.guild_id: row.content for row in vpns},
    )
    with _lock:
        _snapshot = snapshot
        # 指令的 guild_ids 持有同一個 list 物件，必須就地填入；py-cord 同步指令時才讀得到
        instance.jail_guilds[:] = snapshot.jails


def _compile(guild_id: int, table: str, pattern: str, flags: int) -> re.Pattern[str]:
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise StartupError(f"伺服器 {guild_id} 的 {table} 規則不是合法的正規表示式：{exc}") from exc


def keyword_guard(guild_id: int) -> KeywordGuard | None:
    return _snapshot.keyword_guards.get(guild_id)


def nickname_role(guild_id: int) -> NicknameRole | None:
    return _snapshot.nickname_roles.get(guild_id)


def role_divider(guild_id: int) -> int | None:
    """分隔線身分組的 ID。"""
    return _snapshot.role_dividers.get(guild_id)


def jail(guild_id: int) -> JailConfig | None:
    return _snapshot.jails.get(guild_id)


def role_count_default(guild_id: int) -> tuple[int, ...]:
    """`/role count default` 預設查詢的使用者 ID；沒有設定時為空 tuple。"""
    return _snapshot.role_count_users.get(guild_id, ())


def birthdays() -> tuple[Birthday, ...]:
    return _snapshot.birthdays


def info_vpn(guild_id: int) -> str | None:
    return _snapshot.info_vpns.get(guild_id)


def describe() -> str:
    """啟動 log 用的功能啟用清單：各功能啟用的伺服器數，與環境變數功能是否啟用。不含任何 ID 或設定內容。"""
    snapshot = _snapshot
    settings = get_settings()
    counts = {
        "關鍵字防制": len(snapshot.keyword_guards),
        "暱稱身分組": len(snapshot.nickname_roles),
        "分隔線": len(snapshot.role_dividers),
        "懲戒集中營": len(snapshot.jails),
        "人數預設名單": len(snapshot.role_count_users),
        "生日訊息": len(snapshot.birthdays),
        "VPN 說明": len(snapshot.info_vpns),
    }
    switches = {
        "人數紀錄": settings.USER_COUNT_RECORDING,
        "悄悄話轉發": settings.TWITCH_WHISPER_CHANNEL_ID is not None,
        "彩蛋": settings.EASTER_EGG_BOT_ID is not None,
    }
    enabled = "、".join(f"{name} {count}" for name, count in counts.items())
    flags = "、".join(f"{name} {'開' if on else '關'}" for name, on in switches.items())
    return f"伺服器功能（啟用的伺服器數）：{enabled}；{flags}"
