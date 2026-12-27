"""測試用的假 auth server：本機 HTTP 上的 OIDC（discovery、JWKS、token、userinfo）與帳號事件的 JWKS。

受測程式用哪一套 HTTP 函式庫都連得到。金鑰每次執行當場產生，整個 process 共用同一個 server，
所以受測程式快取的 discovery 與 JWKS 跨測試仍然有效。
不依賴 pytest，E2E 的假 OAuth 提供者也用這裡的金鑰簽 ID token。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from functools import cache, lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

from joserfc import jws
from joserfc.jwk import ECKey, RSAKey

SESSION_REVOKED = "https://schemas.openid.net/secevent/caep/event-type/session-revoked"
SET_CONTENT_TYPE = "application/secevent+jwt"
CLIENT_ID = "xingyu-website"
ID_KID = "test-id-key"
SET_KID = "test-set-key"


# functools.cache 依呼叫寫法分鍵（`f()` 與 `f(預設值)` 是兩筆），所以由外層補齊參數後一律以位置參數查快取
@cache
def _rsa_key(kid: str, name: str) -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": kid, "use": "sig", "alg": "RS256"})


@cache
def _ec_key(kid: str, name: str) -> ECKey:
    return ECKey.generate_key("P-256", parameters={"kid": kid, "use": "sig", "alg": "ES256"})


def rsa_key(kid: str = ID_KID, name: str = "id") -> RSAKey:
    """`name` 不同就是不同的私鑰；`kid` 相同、`name` 不同的用來做簽章錯誤的 token。"""
    return _rsa_key(kid, name)


def ec_key(kid: str = SET_KID, name: str = "set") -> ECKey:
    return _ec_key(kid, name)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(header: dict, claims: dict, key=None) -> str:
    """簽出 compact JWS。`alg` 是 none 或 HS256 時手動組（偽造用），HS256 以 `key` bytes 當密鑰。"""
    payload = json.dumps(claims).encode()
    if header["alg"] in ("none", "HS256"):
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(payload)}"
        signature = b"" if header["alg"] == "none" else hmac.new(key, signing_input.encode(), hashlib.sha256).digest()
        return f"{signing_input}.{_b64(signature)}"
    return jws.serialize_compact(header, payload, key, algorithms=[header["alg"]])


def id_token(issuer: str, client_id: str, sub: str, sid: str, nonce: str | None = None) -> str:
    """Hydra 風格的 ID token。"""
    now = int(time.time())
    claims = {
        "iss": issuer,
        "sub": sub,
        "aud": [client_id],
        "iat": now,
        "auth_time": now,
        "exp": now + 3600,
        "sid": sid,
    }
    if nonce is not None:
        claims["nonce"] = nonce
    return sign({"alg": "RS256", "kid": ID_KID}, claims, rsa_key())


def public_jwks(*keys) -> dict:
    return {"keys": [key.as_dict(private=False) for key in keys]}


@dataclass
class TokenRequest:
    headers: dict[str, str]
    content: bytes


class FakeAuthServer:
    """可在測試中調整的假 auth server；每個測試開頭呼叫 `reset()`。"""

    def __init__(self):
        self.issuer = ""
        self.reset()

    def reset(self) -> None:
        #: userinfo 與 ID token 的 sub
        self.account_id = uuid4()
        #: 下一次換到的 ID token 的 sid
        self.sid = str(uuid4())
        self.nonce: str | None = None
        #: 覆寫 ID token：值為 None 的 claim 拿掉
        self.id_claims: dict = {}
        #: "ok"、"missing"（token 回應沒有 id_token）、"bad_signature"、"unsigned"
        self.id_token_mode = "ok"
        self.discovery_fail = False
        self.set_jwks_fail = False
        self.set_keys = [ec_key()]
        self.token_requests: list[TokenRequest] = []

    def _id_token(self) -> str:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "sub": str(self.account_id),
            "aud": [CLIENT_ID],
            "iat": now,
            "auth_time": now,
            "exp": now + 3600,
            "sid": self.sid,
            "nonce": self.nonce,
        } | self.id_claims
        claims = {k: v for k, v in claims.items() if v is not None}
        if self.id_token_mode == "unsigned":
            return sign({"alg": "none"}, claims)
        name = "forger" if self.id_token_mode == "bad_signature" else "id"
        return sign({"alg": "RS256", "kid": ID_KID}, claims, rsa_key(ID_KID, name))

    def get(self, path: str) -> tuple[int, dict]:
        if path == "/.well-known/openid-configuration":
            if self.discovery_fail:
                return 503, {}
            return 200, {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/oauth2/auth",
                "token_endpoint": f"{self.issuer}/oauth2/token",
                "userinfo_endpoint": f"{self.issuer}/userinfo",
                "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
                "id_token_signing_alg_values_supported": ["RS256"],
            }
        if path == "/.well-known/jwks.json":
            return 200, public_jwks(rsa_key())
        if path == "/security-events/jwks.json":
            return (500, {}) if self.set_jwks_fail else (200, public_jwks(*self.set_keys))
        if path == "/userinfo":
            return 200, {"sub": str(self.account_id)}
        return 404, {}

    def post(self, path: str, headers: dict[str, str], content: bytes) -> tuple[int, dict]:
        if path != "/oauth2/token":
            return 404, {}
        self.token_requests.append(TokenRequest(headers, content))
        body = {"access_token": "at", "token_type": "bearer", "expires_in": 3600}
        if self.id_token_mode != "missing":
            body["id_token"] = self._id_token()
        return 200, body


@lru_cache(maxsize=1)
def fake_auth_server() -> FakeAuthServer:
    """啟動（只啟動一次）並回傳假 auth server。"""
    fake = FakeAuthServer()

    class Handler(BaseHTTPRequestHandler):
        def respond(self, result: tuple[int, dict]) -> None:
            status, body = result
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self.respond(fake.get(self.path.split("?", 1)[0]))

        def do_POST(self) -> None:
            content = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            headers = {k.lower(): v for k, v in self.headers.items()}
            self.respond(fake.post(self.path, headers, content))

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.issuer = f"http://127.0.0.1:{server.server_port}"
    Thread(target=server.serve_forever, daemon=True, name="fake-auth-server").start()
    return fake
