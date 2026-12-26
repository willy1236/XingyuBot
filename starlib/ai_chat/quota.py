"""用量上限與 rate limit：每人每分鐘次數、每伺服器每日 token、整把 Gemini key 每日呼叫次數。

`check`／`check_guild` 只讀記憶體，可直接在 bot loop 呼叫；其餘會查 DB 的函式由呼叫端放在 thread。
記憶體在 bot loop 讀、在 worker thread 寫，一律在 `_lock` 內存取（臨界區不含 DB）。

日期有兩種：伺服器 token 與用量統計（`ai_usage_daily`）以台灣日期為鍵；整把 key 的呼叫次數
（`ai_key_usage_daily`）以太平洋日期為鍵，跟 Google 的每日次數同步在太平洋時間午夜重置。
上限在呼叫前檢查，最後一次呼叫可能讓用量超過上限一點。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, fields
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from starlib.database import AIKeyUsageDaily, AIRuntimeConfig, AIUsageDaily, sqldb
from starlib.utils import nowtz

#: Google 的每日次數（RPD）在太平洋時間午夜重置
PACIFIC = ZoneInfo("America/Los_Angeles")
WINDOW_SECONDS = 60
#: 主動插話的用量記在這個 user_id
PROACTIVE_USER_ID = 0
INT32_MAX = 2**31 - 1

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuotaConfig:
    daily_token_limit: int
    per_minute_limit: int
    proactive_cooldown_seconds: int
    #: 整把 key 每個太平洋日的呼叫次數上限（含主動插話）；免費方案每日 500 次，留一點餘裕
    daily_call_limit: int

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if type(value) is not int or not 0 < value <= INT32_MAX:
                raise ValueError(f"{f.name} must be a positive int32, got {value!r}")


DEFAULT_CONFIG = QuotaConfig(
    daily_token_limit=200000,
    per_minute_limit=6,
    proactive_cooldown_seconds=600,
    daily_call_limit=490,
)


@dataclass(frozen=True)
class Usage:
    """一個伺服器（`id` 是 guild_id）或一位成員（`id` 是 user_id，0 是主動插話）某天的用量"""

    id: int
    calls: int
    tokens: int
    limited: int


@dataclass(frozen=True)
class KeyUsage:
    #: 太平洋日期
    day: date
    calls: int


_lock = threading.Lock()
_config = DEFAULT_CONFIG
_day: date = date.min
_guild_tokens: dict[int, int] = {}
_key_day: date = date.min
_key_calls = 0
_recent: dict[int, deque[float]] = {}


def _today() -> date:
    return nowtz().date()


def _key_today() -> date:
    return nowtz().astimezone(PACIFIC).date()


# ── 判斷（讀記憶體）─────────────────────────────────────


def _over_daily(guild_id: int, cfg: QuotaConfig) -> bool:
    """呼叫端持有 `_lock`。"""
    tokens = _guild_tokens.get(guild_id, 0) if _day == _today() else 0
    calls = _key_calls if _key_day == _key_today() else 0
    return tokens >= cfg.daily_token_limit or calls >= cfg.daily_call_limit


def check(guild_id: int, user_id: int) -> Literal["ok", "limited"]:
    """成員觸發 AI 回覆前呼叫。放行時記一次觸發時間；被擋時另在 thread 把該成員當天的 `limited` 加一。"""
    now = time.monotonic()
    with _lock:
        cfg = _config
        for uid in [uid for uid, times in _recent.items() if times[-1] <= now - WINDOW_SECONDS]:
            del _recent[uid]
        recent = _recent.get(user_id)
        if recent is not None:
            while recent[0] <= now - WINDOW_SECONDS:
                recent.popleft()
        over = (recent is not None and len(recent) >= cfg.per_minute_limit) or _over_daily(guild_id, cfg)
        if not over:
            _recent.setdefault(user_id, deque()).append(now)
            return "ok"
    _add_limited_later(_today(), guild_id, user_id)
    return "limited"


def check_guild(guild_id: int) -> Literal["ok", "limited"]:
    """主動插話前呼叫：只看伺服器 token 與整把 key 的呼叫次數，不記 `limited`。"""
    with _lock:
        return "limited" if _over_daily(guild_id, _config) else "ok"


def _add_limited_later(day: date, guild_id: int, user_id: int) -> None:
    # 用 run_in_executor 立即交給 executor：create_task 的 task 若還沒開始，loop 關閉時會被取消、寫入遺失
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _add_limited(day, guild_id, user_id)
        return
    loop.run_in_executor(None, contextvars.copy_context().run, _add_limited, day, guild_id, user_id)


def _add_limited(day: date, guild_id: int, user_id: int) -> None:
    """被擋次數只是統計，寫入失敗記 log，不影響判斷。"""
    try:
        stmt = pg_insert(AIUsageDaily).values(day=day, guild_id=guild_id, user_id=user_id, calls=0, tokens=0, limited=1)
        sqldb.session.execute(
            stmt.on_conflict_do_update(
                index_elements=["day", "guild_id", "user_id"],
                set_={"limited": AIUsageDaily.limited + 1},
            )
        )
        sqldb.session.commit()
    except Exception:
        sqldb.session.rollback()
        _log.exception("quota limited count failed", extra={"guild_id": guild_id, "user_id": user_id})
    finally:
        sqldb.release_session()


# ── 寫入與載入（DB）────────────────────────────────────


def record(guild_id: int, user_id: int | None, tokens: int, *, count_call: bool) -> None:
    """累加用量；`user_id` 為 None 時記在 0（主動插話）。`count_call` 為真時伺服器與整把 key 的呼叫次數各加一
    （主回覆與主動插話傳 True，記憶抽取傳 False）；token 不論哪種都算進伺服器上限。"""
    now = nowtz()
    day, key_day = now.date(), now.astimezone(PACIFIC).date()
    calls = 1 if count_call else 0
    session = sqldb.session
    try:
        stmt = pg_insert(AIUsageDaily).values(
            day=day,
            guild_id=guild_id,
            user_id=PROACTIVE_USER_ID if user_id is None else user_id,
            calls=calls,
            tokens=tokens,
            limited=0,
        )
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["day", "guild_id", "user_id"],
                set_={"calls": AIUsageDaily.calls + calls, "tokens": AIUsageDaily.tokens + tokens},
            )
        )
        if count_call:
            _add_key_calls(key_day, 1)
        session.commit()
    except BaseException:
        session.rollback()
        raise

    global _day, _guild_tokens
    with _lock:
        # 跨日前開始、跨日後才寫完的呼叫只留在 DB，不能把記憶體換回前一天
        if day == _today():
            if day != _day:
                _day, _guild_tokens = day, {}
            _guild_tokens[guild_id] = _guild_tokens.get(guild_id, 0) + tokens
        if count_call:
            _count_key_calls(key_day, 1)


def record_key_calls(calls: int) -> None:
    """只累加整把 key 的呼叫次數：一次觸發裡超過一次的模型請求，與沒有回覆的請求。"""
    key_day = _key_today()
    session = sqldb.session
    try:
        _add_key_calls(key_day, calls)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    with _lock:
        _count_key_calls(key_day, calls)


def _add_key_calls(key_day: date, calls: int) -> None:
    stmt = pg_insert(AIKeyUsageDaily).values(day=key_day, calls=calls)
    sqldb.session.execute(
        stmt.on_conflict_do_update(index_elements=["day"], set_={"calls": AIKeyUsageDaily.calls + calls})
    )


def _count_key_calls(key_day: date, count: int) -> None:
    """呼叫端持有 `_lock`。"""
    global _key_day, _key_calls
    if key_day != _key_today():
        return
    if key_day != _key_day:
        _key_day, _key_calls = key_day, 0
    _key_calls += count


def load() -> None:
    """bot ready 時呼叫：讀上限設定、台灣今天各伺服器的 token 合計、太平洋今天整把 key 的呼叫次數。"""
    session = sqldb.session
    cfg = read_config()
    now = nowtz()
    day, key_day = now.date(), now.astimezone(PACIFIC).date()
    tokens = session.execute(
        select(AIUsageDaily.guild_id, func.sum(AIUsageDaily.tokens))
        .where(AIUsageDaily.day == day)
        .group_by(AIUsageDaily.guild_id)
    ).all()
    key_calls = read_key_usage().calls

    global _config, _day, _guild_tokens, _key_day, _key_calls
    with _lock:
        _config = cfg
        _day, _guild_tokens = day, {gid: int(total) for gid, total in tokens}
        _key_day, _key_calls = key_day, key_calls


def get_config() -> QuotaConfig:
    return _config


def read_config() -> QuotaConfig:
    """DB 裡的設定。後台用這個：bot 還沒 `load()` 時記憶體是預設值，照著存回去會蓋掉自訂的上限。"""
    # 用欄位查詢而非 session.get：測試以 SQL 直接改表時，identity map 裡的舊物件不會反映新值
    cols = [getattr(AIRuntimeConfig, f.name) for f in fields(QuotaConfig)]
    row = sqldb.session.execute(select(*cols).where(AIRuntimeConfig.id == 1)).first()
    if row is None:
        return DEFAULT_CONFIG
    try:
        return QuotaConfig(*row)
    except ValueError:
        _log.error("ai_runtime_config is invalid, using defaults", exc_info=True)
        return DEFAULT_CONFIG


def read_key_usage() -> KeyUsage:
    """DB 裡整把 key 太平洋今天的呼叫次數。"""
    key_day = _key_today()
    calls = sqldb.session.execute(select(AIKeyUsageDaily.calls).where(AIKeyUsageDaily.day == key_day)).scalar()
    return KeyUsage(day=key_day, calls=calls or 0)


def set_config(
    *, daily_token_limit: int, per_minute_limit: int, proactive_cooldown_seconds: int, daily_call_limit: int
) -> QuotaConfig:
    """寫 DB 後替換記憶體中的設定，立即生效。

    Raises:
        ValueError: 任一值不是 1～2^31-1 的整數。
    """
    cfg = QuotaConfig(
        daily_token_limit=daily_token_limit,
        per_minute_limit=per_minute_limit,
        proactive_cooldown_seconds=proactive_cooldown_seconds,
        daily_call_limit=daily_call_limit,
    )
    values = {**asdict(cfg), "updated_at": nowtz()}
    session = sqldb.session
    try:
        stmt = pg_insert(AIRuntimeConfig).values(id=1, **values)
        session.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=values))
        session.commit()
    except BaseException:
        session.rollback()
        raise
    global _config
    with _lock:
        _config = cfg
    return cfg


# ── 查詢（ops console）──────────────────────────────────


def key_usage() -> KeyUsage:
    """整把 key 太平洋今天的呼叫次數；讀記憶體。"""
    key_day = _key_today()
    with _lock:
        return KeyUsage(day=key_day, calls=_key_calls if _key_day == key_day else 0)


def usage_by_guild(day: date) -> list[Usage]:
    """某個台灣日期各伺服器的用量，依 token 由多到少。"""
    rows = sqldb.session.execute(
        select(
            AIUsageDaily.guild_id,
            func.sum(AIUsageDaily.calls),
            func.sum(AIUsageDaily.tokens),
            func.sum(AIUsageDaily.limited),
        )
        .where(AIUsageDaily.day == day)
        .group_by(AIUsageDaily.guild_id)
    ).all()
    return _sorted([Usage(gid, int(calls), int(tokens), int(limited)) for gid, calls, tokens, limited in rows])


def usage_by_member(day: date, guild_id: int) -> list[Usage]:
    """某個台灣日期、某伺服器各成員的用量，依 token 由多到少。"""
    rows = sqldb.session.execute(
        select(AIUsageDaily.user_id, AIUsageDaily.calls, AIUsageDaily.tokens, AIUsageDaily.limited).where(
            AIUsageDaily.day == day, AIUsageDaily.guild_id == guild_id
        )
    ).all()
    return _sorted([Usage(*row) for row in rows])


def _sorted(items: list[Usage]) -> list[Usage]:
    return sorted(items, key=lambda u: (-u.tokens, -u.calls, u.id))
