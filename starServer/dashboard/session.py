"""後台 session：30 天滑動，存在 DashboardSession；session 帶的析域帳號每 60 秒向 auth server 重新確認一次。

session 的身分是一個 Discord 帳號或一個 Twitch 帳號（login_method 區分），析域帳號是附帶欄位。帳號跟隨的確認結果存在記憶體（以 session ID 為 key），
auth server 暫時不可用時沿用上次結果，重啟後則以資料庫的 account_id 為準。
Discord 登入的 session 只跟著帳號升級或降級；析域登入的 session 在域民停權、查無或不再連結這個 Discord 時失效
（沒有 Discord 身分的析域 session 只在域民停權或查無時失效），並帶入域民連結的所有 Twitch 頻道（twitch_channels），
連結增減最慢 60 秒生效；Twitch 登入的 session 不附帶析域帳號，不做帳號跟隨。

require_session 只放行有 Discord 身分的 session（伺服器與個人區端點），require_any_session 只要求已登入。

析域登入的 session 帶登入時的 OIDC sid，auth server 送來登出事件時以 `revoke_oidc_sid` 刪除。撤銷過的 sid 在資料庫
保留 REVOCATION_TTL，登入進行中收到撤銷時 `create_session` 拒絕建立。sid 一律以 SecretStr 傳遞：Sentry 會收區域變數的 repr。
"""

import asyncio
import dataclasses
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from fastapi.requests import Request
from pydantic import SecretStr
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from sqlmodel import col

from starlib import sqldb, website_stats
from starlib.database import DashboardSession, RevokedOidcSid, TwitchBotJoinChannel
from starlib.identity import Account, DirectoryUnavailable
from starlib.identity.resolver import get_directory
from starlib.twitch_audit import AuditActor
from starlib.utils import nowtz

from .config import FLOW_MAX_AGE
from .db import run_db
from .errors import DashboardError

log = logging.getLogger(__name__)

SESSION_COOKIE = "dashboard_session"
SESSION_TTL = timedelta(days=30)
#: 帳號跟隨的重新確認間隔，也是 auth server 不可用後暫停查詢的時間（秒）
FOLLOW_INTERVAL = 60.0
#: 撤銷過的 sid 記多久：要比事件送達後還能用它建立 session 的時間長，即授權碼有效時間（auth server 的 Hydra 預設
#: 10 分鐘，與 FLOW_MAX_AGE 相同）加選擇畫面有效時間，再留一段同長度的餘裕
REVOCATION_TTL = timedelta(seconds=3 * FLOW_MAX_AGE)


class SessionRevoked(Exception):
    """要建立的 session 所屬的 sid 已經撤銷。"""


class SessionStoreError(Exception):
    """帶 sid 的資料庫寫入失敗；只帶原例外的類別名稱，原訊息含 SQL 參數。"""


@dataclass(frozen=True)
class TwitchIdentity:
    id: str
    login: str
    name: str
    avatar: str | None


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    #: 沒有 Discord 身分（Twitch 登入）時為 None
    discord_user_id: str | None
    name: str
    avatar: str | None
    #: 這個 session 帶的析域帳號；沒有連結時為 None
    account_id: UUID | None = None
    #: 域民代號；有析域帳號但 auth server 暫時查不到時為 None
    account_username: str | None = None
    #: 是否由析域登入建立
    via_domalyze: bool = False
    #: 該域民連結的 Discord ID（依數值由小到大）；沒有析域帳號時為空
    discord_ids: tuple[int, ...] = ()
    #: 析域帳號資訊是否沿用舊結果（auth server 暫時不可用）
    stale: bool = False
    #: discord、domalyze 或 twitch
    login_method: str = "discord"
    twitch: TwitchIdentity | None = None
    #: 這個 session 自己的 Twitch 頻道（Twitch 登入是自己，析域登入是連結的所有 Twitch）；
    #: 擔任 mod 的頻道不在這裡，由 `channels.find_channel` 經 `channel_mods` 另外確認
    twitch_channels: tuple[TwitchIdentity, ...] = ()

    @property
    def identity_key(self) -> str:
        """主身分 key：有 Discord 時是 Discord ID，Twitch 登入是 twitch:<id>，沒有 Discord 的析域登入是 domalyze:<account_id>。"""
        if self.discord_user_id is not None:
            return self.discord_user_id
        if self.twitch is not None:
            return f"twitch:{self.twitch.id}"
        return f"domalyze:{self.account_id}"


@dataclass(frozen=True)
class DiscordSessionInfo(SessionInfo):
    """保證有 Discord 身分的 session；require_session 回傳這個型別。"""

    discord_user_id: str


def audit_actor(info: SessionInfo) -> AuditActor:
    """session 的操作者，供營運入口（停權、解除停權）的修改紀錄使用：Twitch 登入記 Twitch 帳號，有 Discord 身分的記 Discord 帳號，
    沒有 Discord 的析域登入記析域帳號。頻道後台的修改改用 `channels.ChannelAccess.actor`，一律記 Twitch 帳號。"""
    if info.login_method == "twitch" and info.twitch is not None:
        return AuditActor("twitch", info.twitch.id, info.twitch.name)
    if info.discord_user_id is not None:
        return AuditActor("discord", info.discord_user_id, info.name)
    if info.account_id is not None:
        return AuditActor("domalyze", str(info.account_id), info.account_username or info.name)
    raise ValueError("session 沒有可記錄的操作者身分")


def _now() -> datetime:
    return nowtz()


def set_session_cookie(response, session_id: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, session_id, max_age=int(SESSION_TTL.total_seconds()), httponly=True, secure=True, samesite="lax"
    )


def delete_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=True, samesite="lax")


def _info(row: DashboardSession) -> SessionInfo:
    twitch = (
        None
        if row.twitch_user_id is None
        else TwitchIdentity(row.twitch_user_id, row.twitch_login or "", row.twitch_name or "", row.twitch_avatar)
    )
    extra = {
        "account_id": row.account_id,
        "via_domalyze": row.via_domalyze,
        "login_method": row.login_method,
        "twitch": twitch,
        "twitch_channels": (twitch,) if twitch is not None and row.login_method == "twitch" else (),
    }
    if row.discord_user_id is None:
        return SessionInfo(row.session_id, None, row.name, row.avatar, **extra)
    return DiscordSessionInfo(row.session_id, row.discord_user_id, row.name, row.avatar, **extra)


def _touch(session_id: str) -> SessionInfo | None:
    """查到未過期的 session 就更新最後使用時間並回傳；過期的順手刪掉。讀出後被別處刪除的視為不存在。"""
    s = sqldb.session
    row = s.get(DashboardSession, session_id, populate_existing=True)
    if row is None:
        return None
    now = _now()
    if now - row.last_used_at > SESSION_TTL:
        s.delete(row)
        s.commit()
        return None
    row.last_used_at = now
    s.add(row)
    try:
        s.commit()
        return _info(row)  # commit 後讀屬性會重新查這一列
    except StaleDataError, ObjectDeletedError:
        s.rollback()
        return None


def lookup_session(session_id: str | None) -> SessionInfo | None:
    """只讀地查 session：不續期、不刪除、不做帳號跟隨；沒帶、不存在或已過期回 None。

    析域登入的頻道清單（twitch_channels）與帳號資訊要跟隨後才有；需要它們時改用 `lookup_followed_session`。
    """
    if not session_id:
        return None
    row = sqldb.session.get(DashboardSession, session_id, populate_existing=True)
    if row is None or _now() - row.last_used_at > SESSION_TTL:
        return None
    return _info(row)


# ====== sid 撤銷 ======
def _hiding_sql_params[T](query: Callable[[], T]) -> T:
    """執行參數含 sid 的資料庫操作，失敗改拋 SessionStoreError。"""
    try:
        return query()
    except SQLAlchemyError as exc:
        failure = type(exc).__name__
    # 在 except 之外拋出：原例外不留在例外鏈上
    raise SessionStoreError(failure)


def _lock_sid(s: Session, oidc_sid: SecretStr) -> None:
    """鎖住這個 sid 直到目前交易結束。

    建立與撤銷都要先拿這個鎖再讀寫，否則撤銷可能落在「檢查通過」與「寫入」之間，兩邊都漏掉。
    列還不存在時沒有列可鎖，所以用 advisory lock。
    """
    s.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(oidc_sid.get_secret_value(), 0))))


def _revocation_recorded(s: Session, oidc_sid: SecretStr) -> bool:
    query = select(RevokedOidcSid.expires_at).where(  # pyright: ignore[reportArgumentType, reportCallIssue]
        col(RevokedOidcSid.oidc_sid) == oidc_sid.get_secret_value(), col(RevokedOidcSid.expires_at) > _now()
    )
    return s.execute(query).first() is not None


def _delete_expired_revocations(s: Session) -> None:
    s.execute(delete(RevokedOidcSid).where(col(RevokedOidcSid.expires_at) <= _now()))


def is_sid_revoked(oidc_sid: SecretStr) -> bool:
    """Raises:
    SessionStoreError: 資料庫失敗。
    """
    return _hiding_sql_params(lambda: _revocation_recorded(sqldb.session, oidc_sid))


def revoke_oidc_sid(oidc_sid: SecretStr) -> None:
    """記下撤銷並刪除這個 sid 的所有 session，同一個交易提交。重複呼叫結果相同。

    Raises:
        SessionStoreError: 資料庫失敗，撤銷沒有記下、session 還在。
    """

    def record(s: Session) -> None:
        _lock_sid(s, oidc_sid)
        _delete_expired_revocations(s)
        expires_at = _now() + REVOCATION_TTL
        s.execute(
            pg_insert(RevokedOidcSid)
            .values(oidc_sid=oidc_sid.get_secret_value(), expires_at=expires_at)
            .on_conflict_do_update(index_elements=["oidc_sid"], set_={"expires_at": expires_at})
        )

    _hiding_sql_params(
        lambda: _delete_sessions_where(col(DashboardSession.oidc_sid) == oidc_sid.get_secret_value(), before=record)
    )


def create_session(
    discord_user_id: str | None,
    name: str,
    avatar: str | None,
    replace_session_id: str | None = None,
    *,
    account_id: UUID | None = None,
    via_domalyze: bool = False,
    oidc_sid: SecretStr | None = None,
    twitch: TwitchIdentity | None = None,
) -> str:
    """建立新 session，登入方式由參數決定：帶 twitch 是 Twitch 登入，via_domalyze 是析域登入，其餘是 Discord 登入。
    via_domalyze 與 oidc_sid 一起給。

    cookie 帶著的舊 session（不論是不是同一個帳號）一併刪掉，換帳號時就不會留著舊帳號的 session。

    Raises:
        SessionRevoked: oidc_sid 已撤銷，什麼都沒寫入。
        SessionStoreError: 帶 oidc_sid 時資料庫失敗。
    """
    if twitch is not None and (via_domalyze or discord_user_id is not None):
        raise ValueError("Twitch 登入的 session 不帶 Discord 身分，也不是析域登入")
    if twitch is None and discord_user_id is None and not (via_domalyze and account_id is not None):
        raise ValueError("session 需要 Discord 身分、Twitch 身分，或析域登入的析域帳號")
    if via_domalyze != (oidc_sid is not None):
        raise ValueError("析域登入的 session 一定帶 sid，其他登入方式不帶")
    login_method = "twitch" if twitch is not None else "domalyze" if via_domalyze else "discord"
    session_id = secrets.token_urlsafe(32)

    def write() -> bool:
        """回傳 False 表示 sid 已撤銷，什麼都沒寫入。"""
        s = sqldb.session
        if oidc_sid is not None:
            _lock_sid(s, oidc_sid)
            if _revocation_recorded(s, oidc_sid):
                s.rollback()
                return False
        _delete_expired_revocations(s)
        # 順手清掉已過期的 session，沒有人再用到的列才不會一直留在表裡
        s.execute(delete(DashboardSession).where(DashboardSession.last_used_at < _now() - SESSION_TTL))  # pyright: ignore[reportArgumentType]
        if replace_session_id:
            s.execute(delete(DashboardSession).where(DashboardSession.session_id == replace_session_id))  # pyright: ignore[reportArgumentType]
            _followed.pop(replace_session_id, None)
        _prune_followed()
        s.add(
            DashboardSession(  # pyright: ignore[reportCallIssue] 自訂 __table_args__ 的 model，pyright 誤判為必填欄位
                session_id=session_id,
                discord_user_id=discord_user_id,
                name=name,
                avatar=avatar,
                account_id=account_id,
                via_domalyze=via_domalyze,
                oidc_sid=None if oidc_sid is None else oidc_sid.get_secret_value(),
                login_method=login_method,
                twitch_user_id=None if twitch is None else twitch.id,
                twitch_login=None if twitch is None else twitch.login,
                twitch_name=None if twitch is None else twitch.name,
                twitch_avatar=None if twitch is None else twitch.avatar,
            )
        )
        s.commit()
        return True

    if not (write() if oidc_sid is None else _hiding_sql_params(write)):
        raise SessionRevoked
    return session_id


def _delete_sessions_where(condition, *, before: Callable[[Session], None] | None = None) -> None:
    """刪除符合條件的 session 並清掉它們的記憶體紀錄後提交；`before` 的寫入併在同一個交易。"""
    s = sqldb.session
    if before is not None:
        before(s)
    deleted = s.execute(
        delete(DashboardSession).where(condition).returning(DashboardSession.session_id)  # pyright: ignore[reportArgumentType, reportCallIssue]
    ).scalars()
    for session_id in deleted:
        _followed.pop(session_id, None)
        # 進行中的確認跑完時看到自己已不在 _inflight，就不會把結果寫回 _followed
        _inflight.pop(session_id, None)
    s.commit()


def delete_user_sessions(discord_user_id: str) -> None:
    _delete_sessions_where(DashboardSession.discord_user_id == discord_user_id)


def delete_account_sessions(account_id: UUID) -> None:
    """刪除同一個析域帳號、而且沒有 Discord 身分的析域 session（有 Discord 的 session 以 Discord 帳號為單位）。"""
    _delete_sessions_where(
        and_(
            col(DashboardSession.account_id) == account_id,
            col(DashboardSession.discord_user_id).is_(None),
            col(DashboardSession.login_method) == "domalyze",
        )
    )


def delete_twitch_user_sessions(twitch_user_id: str) -> None:
    _delete_sessions_where(DashboardSession.twitch_user_id == twitch_user_id)


# ====== 帳號跟隨 ======
@dataclass(frozen=True)
class _Followed:
    checked_at: float
    account_id: UUID | None
    account_username: str | None
    discord_ids: tuple[int, ...]
    stale: bool
    #: 析域登入的 session 可以管理的 Twitch 頻道；其他登入方式為空
    twitch_channels: tuple[TwitchIdentity, ...] = ()
    #: 析域登入的 session 已失效（只在確認當下使用，不存進 _followed）
    revoked: bool = False


# session ID -> 最近一次確認結果
_followed: dict[str, _Followed] = {}
# session ID -> 進行中的確認；同一個 session 同時到的請求共用同一次
_inflight: dict[str, asyncio.Task[_Followed]] = {}
# auth server 不可用後，這個時間點（monotonic）之前不再查詢
_unavailable_until = 0.0


def _prune_followed() -> None:
    """清掉超過 session 有效期沒再確認的項目：那些 session 已過期，或已在別處被刪除。"""
    cutoff = time.monotonic() - SESSION_TTL.total_seconds()
    for session_id in [k for k, v in _followed.items() if v.checked_at < cutoff]:
        del _followed[session_id]


def _channels_of(account: Account) -> tuple[TwitchIdentity, ...]:
    """析域帳號連結的 Twitch 頻道：名稱與頭像取自 TwitchBotJoinChannel，沒有列的用 passport 的顯示名稱。

    TwitchBotJoinChannel 沒有的頻道順手新增一列 inactive（與 Twitch 登入相同）；已有的列不動，列都在時不寫入。
    """
    names: dict[int, str | None] = {}
    for passport in account.twitch_passports:
        if passport.subject.isdecimal():
            names.setdefault(int(passport.subject), passport.username)
    if not names:
        return ()
    s = sqldb.session
    rows = {
        row.twitch_id: row
        for row in s.execute(select(TwitchBotJoinChannel).where(TwitchBotJoinChannel.twitch_id.in_(names)))  # pyright: ignore[reportAttributeAccessIssue]
        .scalars()
        .all()
    }
    missing = [i for i in names if i not in rows]
    if missing:
        s.execute(
            pg_insert(TwitchBotJoinChannel)
            .values([{"twitch_id": i, "display_name": names[i], "first_seen_at": _now()} for i in missing])
            .on_conflict_do_nothing(index_elements=["twitch_id"])
        )
    s.commit()
    channels = []
    for twitch_id, passport_name in names.items():
        row = rows.get(twitch_id)
        name = (None if row is None else row.display_name) or passport_name or str(twitch_id)
        channels.append(
            TwitchIdentity(
                str(twitch_id),
                (row.login if row is not None else None) or "",
                name,
                None if row is None else row.avatar_url,
            )
        )
    return tuple(sorted(channels, key=lambda c: (c.name.casefold(), c.id)))


async def _followed_from_account(account: Account, now: float) -> _Followed:
    channels = await run_db(lambda: _channels_of(account))
    return _Followed(now, account.account_id, account.username, account.discord_ids, False, channels)


async def remember_account(session_id: str, account: Account) -> None:
    """記下剛登入時已查到的析域帳號，登入後的第一個請求不必再向 auth server 確認。"""
    _followed[session_id] = await _followed_from_account(account, time.monotonic())


def _delete_session(session_id: str) -> None:
    _delete_sessions_where(DashboardSession.session_id == session_id)


def _save_account_id(session_id: str, account_id: UUID | None) -> None:
    s = sqldb.session
    s.execute(
        update(DashboardSession).where(DashboardSession.session_id == session_id).values(account_id=account_id)  # pyright: ignore[reportArgumentType]
    )
    s.commit()


def _fallback(info: SessionInfo, previous: _Followed | None, now: float) -> _Followed:
    """auth server 不可用：有舊結果就沿用，沒有就以資料庫的 account_id 為準，代號未知、只帶 session 的 Discord。"""
    if previous is not None:
        return dataclasses.replace(previous, checked_at=now, stale=True)
    has_discord = info.account_id is not None and info.discord_user_id is not None
    discord_ids = (int(info.discord_user_id),) if has_discord else ()  # pyright: ignore[reportArgumentType]
    return _Followed(now, info.account_id, None, discord_ids, True)


async def _check(info: SessionInfo, now: float) -> _Followed:
    """Discord 登入的 session：以這個 Discord 目前連結、未停權的域民為準（合併後就是存續帳號）。
    析域登入的 session：以 session 的域民為準（合併後改帶存續帳號）；查無、停權或不再連結這個 Discord 時失效。

    Raises:
        DirectoryUnavailable: auth server 沒給出明確答案。
    """
    discord_id = None if info.discord_user_id is None else int(info.discord_user_id)
    if info.via_domalyze:
        resolved = None if info.account_id is None else await get_directory().find_by_account_id(info.account_id)
        account = None if resolved is None else resolved.account
        if account is None or account.suspended or (discord_id is not None and discord_id not in account.discord_ids):
            return _Followed(now, None, None, (), False, revoked=True)
        return await _followed_from_account(account, now)

    if discord_id is None:
        return _Followed(now, None, None, (), False)
    account = await get_directory().find_by_discord(discord_id)
    if account is None or account.suspended:
        return _Followed(now, None, None, (), False)
    return _Followed(now, account.account_id, account.username, account.discord_ids, False)


async def _refresh(info: SessionInfo, previous: _Followed | None, now: float) -> _Followed:
    """向 auth server 重新確認並記下結果；帳號有變就寫回資料庫，失效就刪除 session。不 raise DirectoryUnavailable。"""
    global _unavailable_until
    try:
        result = await _check(info, now)
    except DirectoryUnavailable:
        _unavailable_until = now + FOLLOW_INTERVAL
        result = _fallback(info, previous, now)
    if result.revoked:
        await run_db(lambda: _delete_session(info.session_id))
        return result
    if result.account_id != info.account_id:
        await run_db(lambda: _save_account_id(info.session_id, result.account_id))
    if _inflight.get(info.session_id) is asyncio.current_task():
        _followed[info.session_id] = result
    return result


async def _refresh_once(info: SessionInfo, previous: _Followed | None, now: float) -> _Followed:
    task = _inflight.get(info.session_id)
    if task is None:
        task = asyncio.ensure_future(_refresh(info, previous, now))
        _inflight[info.session_id] = task
        task.add_done_callback(
            lambda t: _inflight.pop(info.session_id) if _inflight.get(info.session_id) is t else None
        )
    # shield：一個請求被取消時，不連帶取消其他請求共用的確認
    return await asyncio.shield(task)


async def follow_account[S: SessionInfo](info: S, *, force: bool = False) -> S:
    """補上 session 的析域帳號；距上次確認超過 60 秒（或 force）才向 auth server 重新確認。Twitch 登入的 session 不跟隨，原樣回傳。

    Raises:
        DashboardError: 401 session_expired，析域登入的 session 已失效（已刪除）。
    """
    if info.login_method == "twitch":
        return info
    now = time.monotonic()
    previous = _followed.get(info.session_id)
    if previous is not None and not force and now - previous.checked_at < FOLLOW_INTERVAL:
        result = previous
    elif now < _unavailable_until:
        result = _fallback(info, previous, now)
        _followed[info.session_id] = result
    else:
        result = await _refresh_once(info, previous, now)
    if result.revoked:
        raise DashboardError(401, "session_expired")
    return dataclasses.replace(
        info,
        account_id=result.account_id,
        account_username=result.account_username,
        discord_ids=result.discord_ids,
        stale=result.stale,
        twitch_channels=result.twitch_channels,
    )


async def lookup_followed_session(session_id: str | None) -> SessionInfo | None:
    """查 session 並補上帳號跟隨的結果，給整頁導覽的端點（/to/*）用，這些端點不能回 JSON 錯誤。

    析域登入的頻道清單（twitch_channels）與帳號資訊要跟隨後才有，`lookup_session` 沒有。
    沒帶、不存在、已過期，或析域帳號已停權或查無（session 失效）時回 None。
    不續期；但帳號跟隨照常運作：析域帳號失效時會刪除 session，帳號有變（例如合併）時會把新的 account_id 寫回 session。
    """
    info = await run_db(lambda: lookup_session(session_id))
    if info is None:
        return None
    try:
        return await follow_account(info)
    except DashboardError:
        return None


async def require_any_session(request: Request) -> SessionInfo:
    """驗證 session 的 dependency（Discord 或 Twitch 身分皆可），並補上帳號跟隨的結果。

    續期用的 Set-Cookie 不在這裡設：端點拋例外時 exception handler 會產生新的 response，這裡設的 cookie 會遺失。
    只在 request.state 記下，由 session_cookie_middleware 在回應出去時統一補。

    Raises:
        DashboardError: 401 session_expired。
    """
    session_id = request.cookies.get(SESSION_COOKIE)
    info = await run_db(lambda: _touch(session_id)) if session_id else None
    if info is None:
        if session_id:
            _followed.pop(session_id, None)
        request.state.dashboard_clear_cookie = True
        raise DashboardError(401, "session_expired")
    request.state.dashboard_renew_session = info.session_id
    try:
        info = await follow_account(info)
    except DashboardError:
        request.state.dashboard_clear_cookie = True
        raise
    if info.discord_user_id is not None:
        await _record_activity(int(info.discord_user_id))
    return info


async def require_session(request: Request) -> DiscordSessionInfo:
    """伺服器與個人區端點用的 dependency：只放行有 Discord 身分的 session。

    Raises:
        DashboardError: 401 session_expired；403 discord_required（沒有 Discord 身分）。
    """
    info = await require_any_session(request)
    if not isinstance(info, DiscordSessionInfo):
        raise DashboardError(403, "discord_required")
    return info


async def _record_activity(discord_id: int) -> None:
    """記下這個 Discord 本週有使用網站（T-10 連結率統計）；記錄失敗不影響請求。"""
    if not website_stats.needs_recording(discord_id):
        return
    try:
        await run_db(lambda: website_stats.record_activity(discord_id))
    except Exception:
        log.exception("record website activity failed")


async def session_cookie_middleware(request: Request, call_next):
    response = await call_next(request)
    if getattr(request.state, "dashboard_clear_cookie", False):
        delete_session_cookie(response)
    elif (session_id := getattr(request.state, "dashboard_renew_session", None)) is not None:
        set_session_cookie(response, session_id)
    return response
