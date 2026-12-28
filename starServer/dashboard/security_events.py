"""`POST /security-events`：接收析域帳號的帳號事件（SET, RFC 8417），登出事件讓帶該 sid 的 session 失效。

auth server 以 RFC 8935 的 push 方式投遞，非 202 會重送：401 是 Bearer token 不符或網站沒設定，400 是事件本身不合格，
503 是暫時拿不到簽章公鑰，500 是資料庫失敗。`iat` 不設時間窗，因為重送的事件可能是數天前簽發的。
只處理 session-revoked，其他事件回 202 忽略。網址不在 /dashboard/* 下，不受 CSRF 與登入檢查，防護靠 token 與簽章。

`fetch_signing_key` 也給析域登入驗 ID token 用。
"""

import hmac
import logging

import httpx
from fastapi import APIRouter
from fastapi.requests import Request
from fastapi.responses import Response
from joserfc import jws, jwt
from joserfc.errors import InvalidKeyIdError
from joserfc.jwk import Key, KeySet
from pydantic import SecretStr

from starlib.settings import get_settings

from . import config
from .db import run_db
from .session import revoke_oidc_sid

log = logging.getLogger(__name__)

to_router = APIRouter()

SESSION_REVOKED = "https://schemas.openid.net/secevent/caep/event-type/session-revoked"
CONTENT_TYPE = "application/secevent+jwt"
HTTP_TIMEOUT = 5.0


# ====== 簽章公鑰 ======
# JWKS 網址 -> 最近一次抓到的公鑰
_key_sets: dict[str, KeySet] = {}


async def fetch_signing_key(jwks_url: str, kid: str) -> Key:
    """JWKS 裡這個 kid 的公鑰；快取裡沒有就重抓一次（金鑰輪替）。

    Raises:
        InvalidKeyIdError: 重抓後仍沒有這個 kid。
        Exception: JWKS 抓不到或格式不對。
    """
    cached = _key_sets.get(jwks_url)
    if cached is not None and any(key.kid == kid for key in cached):
        return cached.get_by_kid(kid)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        resp = await client.get(jwks_url)
        resp.raise_for_status()
        fetched = _key_sets[jwks_url] = KeySet.import_key_set(resp.json())
    if not any(key.kid == kid for key in fetched):
        raise InvalidKeyIdError
    return fetched.get_by_kid(kid)


# ====== 接收 ======
def _authorized(request: Request) -> bool:
    expected_token = get_settings().DASHBOARD_SECURITY_EVENT_TOKEN
    scheme, _, presented_token = request.headers.get("authorization", "").partition(" ")
    if expected_token is None or not expected_token.get_secret_value() or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(presented_token.encode(), expected_token.get_secret_value().encode())


def _reject(status: int, reason: str) -> Response:
    log.warning("Security event rejected: %s", reason)
    return Response(status_code=status)


@to_router.post("/security-events")
async def receive_security_event(request: Request) -> Response:
    try:
        return await _receive(request)
    except Exception as exc:
        # 例外不能離開這個端點，也不帶 exc_info：訊息（SQL 參數）與堆疊的區域變數（原始 header、事件內容）含 sid 與 token
        log.error("Security event processing failed: %s", type(exc).__name__)
        return Response(status_code=500)


async def _receive(request: Request) -> Response:
    if not _authorized(request):
        return _reject(401, "unauthorized")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != CONTENT_TYPE:
        return _reject(400, "content type")

    set_token = await request.body()
    try:
        header = jws.extract_compact(set_token).headers()
        kid = header["kid"]
        if header["alg"] != "ES256" or header.get("typ") != "secevent+jwt" or not isinstance(kid, str):
            return _reject(400, "header")
    except Exception as exc:
        return _reject(400, f"header {type(exc).__name__}")

    issuer, client_id, *_ = config.oidc_settings()
    try:
        key = await fetch_signing_key(f"{issuer}/security-events/jwks.json", kid)
    except Exception as exc:
        return _reject(503, f"signing key {type(exc).__name__}")

    try:
        token_claims = jwt.decode(set_token, key, algorithms=["ES256"]).claims
        audience = token_claims["aud"]
        if token_claims["iss"] != issuer or client_id not in (audience if isinstance(audience, list) else [audience]):
            return _reject(400, "issuer or audience")
        events = token_claims["events"]
        if not isinstance(events, dict):
            return _reject(400, "events")
        if SESSION_REVOKED not in events:
            return Response(status_code=202)
        issued_at, token_id = token_claims["iat"], token_claims["jti"]
        if not isinstance(issued_at, int | float) or isinstance(issued_at, bool):
            return _reject(400, "iat")
        if not isinstance(token_id, str) or not token_id:
            return _reject(400, "jti")
        if not isinstance(events[SESSION_REVOKED], dict):
            return _reject(400, "events")
        subject = token_claims["sub_id"]
        if subject["format"] != "opaque" or not isinstance(subject["id"], str) or not subject["id"]:
            return _reject(400, "sub_id")
        oidc_sid = SecretStr(subject["id"])
    except Exception as exc:
        return _reject(400, f"claims {type(exc).__name__}")

    await run_db(lambda: revoke_oidc_sid(oidc_sid))
    return Response(status_code=202)
