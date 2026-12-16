"""實況主 Twitch token（OAuth client #3）的取得與續期。web 與 Twitch bot 兩個 process 都只經這裡取 token。

Twitch 換新 token 時舊的 refresh token 立刻失效，所以兩個 process 同時續期會讓後到的那個失敗。
續期時用 PostgreSQL 的 SELECT ... FOR UPDATE 鎖住那筆 token，拿到鎖後重查有效期，已被別人換新就直接用。
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from sqlmodel import select

from starlib.database import APIType, OAuthToken, sqldb
from starlib.exceptions import FeatureNotConfiguredError
from starlib.oauth.twitch_oauth import TwitchOAuth

log = logging.getLogger(__name__)

# 實況主授權用的 OAuth client（bot 自己用的是 #2）
BROADCASTER_CLIENT_SEQ = 3
BOT_CLIENT_SEQ = 2
MODERATORS_URL = "https://api.twitch.tv/helix/moderation/moderators"
# access token 剩不到這段時間就續期
REFRESH_MARGIN = timedelta(minutes=10)
REQUEST_TIMEOUT = 5.0

#: 實況主授權給 bot 的權限；twitch_chatbot.USER_SCOPE 是 bot 帳號自己的，不要混用
ENABLE_SCOPES = [
    "channel:manage:moderators",
    "moderation:read",
    "moderator:read:followers",
    "channel:read:subscriptions",
    "channel:read:redemptions",
    "channel:read:predictions",
    "user:read:blocked_users",
]

#: 聊天室 `!title`、`!game` 修改實況資訊要的權限。獨立於 `ENABLE_SCOPES`：既有頻道沒有重新授權也不算 scope_missing，
#: 只是不能改標題與分類；新啟用的頻道在啟用時一併授權
STREAM_INFO_SCOPES = ["channel:manage:broadcast"]


@dataclass(frozen=True, slots=True)
class TokenInvalid:
    """拿不到可用的 token。missing：沒有授權過；revoked：refresh token 已失效，要實況主重新授權；
    unavailable：Twitch 暫時無法回應，授權本身可能仍然有效；not_configured：沒有設定實況主授權的 Twitch 應用程式。"""

    reason: Literal["missing", "revoked", "unavailable", "not_configured"]


TokenState = Literal["ok", "missing", "scope_missing", "revoked"]


def missing_scopes(token: OAuthToken | None) -> list[str]:
    """token 缺少的 `ENABLE_SCOPES`，依 `ENABLE_SCOPES` 的順序；沒有 token 時是全部。"""
    granted = set(token.scope or ()) if token is not None else set()
    return [scope for scope in ENABLE_SCOPES if scope not in granted]


def has_stream_info_scope(token: OAuthToken | None) -> bool:
    """token 是否已授權 `STREAM_INFO_SCOPES`；沒有 token 時是 False。"""
    granted = set(token.scope or ()) if token is not None else set()
    return set(STREAM_INFO_SCOPES) <= granted


def stream_info_granted(twitch_id: int) -> bool:
    """實況主的 DB token 是否已授權改標題與分類。同步函式，要在 worker thread 上呼叫。"""
    client = sqldb.get_oauth_client(APIType.Twitch, BROADCASTER_CLIENT_SEQ)
    return has_stream_info_scope(sqldb.get_oauth_token(str(twitch_id), client.credential_id))


def token_state(token: OAuthToken | None) -> TokenState:
    """只看 DB 判定實況主 token 的狀態，不對 Twitch 發請求；access token 過期是正常狀態（用到才續期），不算問題。

    沒有 token 或 `refresh_token` 為空是 missing，續期曾被拒（`refresh_failed_at`）是 revoked，scope 不足是 scope_missing。
    """
    if token is None or not token.refresh_token:
        return "missing"
    if token.refresh_failed_at is not None:
        return "revoked"
    if missing_scopes(token):
        return "scope_missing"
    return "ok"


async def broadcaster_token(twitch_id: int) -> str | TokenInvalid:
    """回傳實況主可用的 access token；快過期（10 分鐘內）時先用 refresh token 換新並寫回 DB。不 raise。

    DB 與續期的同步工作丟到 asyncio 預設 executor，給 Twitch bot 用。web 端有自己限制連線數的 executor，
    要用 `starServer.dashboard.twitch_control.broadcaster_token`，它經 `run_db` 呼叫 `broadcaster_token_blocking`。
    """
    return await asyncio.to_thread(broadcaster_token_blocking, twitch_id)


def broadcaster_token_blocking(twitch_id: int) -> str | TokenInvalid:
    """`broadcaster_token` 的同步版：會讀寫 DB、續期時最多等 Twitch 5 秒，要在 worker thread 上呼叫。不 raise。"""
    try:
        return _broadcaster_token(twitch_id)
    except FeatureNotConfiguredError:
        # 沒設定實況主授權 client 是部署選擇，不是錯誤；每次查詢都會走到這裡，所以不記 ERROR
        log.debug("Twitch 實況主授權 client 未設定", exc_info=True)
        return TokenInvalid("not_configured")
    except Exception:
        log.exception("取得實況主 %s 的 token 失敗", twitch_id)
        return TokenInvalid("unavailable")


_bot_user_id: str | None = None


def bot_user_id_blocking() -> str:
    """bot 帳號的 Twitch user id（OAuth client #2 的 token 所屬使用者），查到後快取。會讀 DB，要在 worker thread 上呼叫。

    Raises:
        RuntimeError: bot 帳號的 token 沒有 user_id；這時不快取，下次呼叫會重查。
    """
    global _bot_user_id
    if _bot_user_id is None:
        user_id = sqldb.get_bot_oauth_token(APIType.Twitch, BOT_CLIENT_SEQ).user_id
        if user_id is None:
            raise RuntimeError("bot 帳號的 OAuthToken 沒有 user_id")
        _bot_user_id = user_id
    return _bot_user_id


def _fresh(token: OAuthToken, now: datetime) -> bool:
    return token.expires_at is not None and token.expires_at - now > REFRESH_MARGIN


def _broadcaster_token(twitch_id: int) -> str | TokenInvalid:
    # 在 to_thread 的 worker thread 上執行：用完要釋放該 thread 的 session，不讓交易一直停著
    try:
        client = sqldb.get_oauth_client(APIType.Twitch, BROADCASTER_CLIENT_SEQ)
        user_id = str(twitch_id)
        token = sqldb.get_oauth_token(user_id, client.credential_id)
        if token is None or not token.refresh_token:
            return TokenInvalid("missing")
        if _fresh(token, datetime.now(UTC)):
            return token.access_token
        return _refresh_locked(client.credential_id, user_id, client.client_id, client.client_secret)
    finally:
        sqldb.release_session()


def _refresh_locked(credential_id: int, user_id: str, client_id: str, client_secret: str) -> str | TokenInvalid:
    session = sqldb.session
    stmt = (
        select(OAuthToken)
        .where(OAuthToken.client_credential_id == credential_id, OAuthToken.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    try:
        token = session.exec(stmt).one_or_none()
        if token is None or not token.refresh_token:
            session.rollback()
            return TokenInvalid("missing")
        now = datetime.now(UTC)
        if _fresh(token, now):
            # 等鎖的期間別人已經換新
            access_token = token.access_token
            session.rollback()
            return access_token

        try:
            response = httpx.post(
                TwitchOAuth.token_url,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": token.refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            log.warning("續期 %s 的 token 時連不上 Twitch：%r", user_id, exc)
            return _unavailable(session, token, now)
        if response.status_code in (400, 401):
            log.warning("%s 的 refresh token 已失效：%s", user_id, response.text)
            # 留在 DB 給營運入口統計；已標記過就不重寫，保留第一次失敗的時間
            if token.refresh_failed_at is None:
                token.refresh_failed_at = now
                session.add(token)
                session.commit()
            else:
                session.rollback()
            return TokenInvalid("revoked")
        if response.status_code != 200:
            log.warning("續期 %s 的 token 失敗：%s %s", user_id, response.status_code, response.text)
            return _unavailable(session, token, now)

        data = response.json()
        token.access_token = data["access_token"]
        token.refresh_token = data.get("refresh_token", token.refresh_token)
        token.expires_at = now + timedelta(seconds=data.get("expires_in", 0))
        if scope := data.get("scope"):
            token.scope = scope if isinstance(scope, list) else scope.split(" ")
        token.refresh_failed_at = None
        session.add(token)
        session.commit()
        return token.access_token
    except Exception:
        session.rollback()
        raise


def _unavailable(session, token: OAuthToken, now: datetime) -> str | TokenInvalid:
    """Twitch 暫時無法回應：舊的 access token 還沒過期就繼續用，過期了才算拿不到。"""
    access_token, expires_at = token.access_token, token.expires_at
    session.rollback()
    if expires_at is not None and expires_at > now:
        return access_token
    return TokenInvalid("unavailable")
