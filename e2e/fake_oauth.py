"""本機 OAuth 提供者，保留真實授權 URL、token 交換與 userinfo 請求。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit


@dataclass
class Provider:
    redirect_uri: str
    user: dict
    url: str = ""
    outcome: str = "success"
    authorize: list[dict] = field(default_factory=list)
    exchanges: list[dict] = field(default_factory=list)


@contextmanager
def provider(redirect_uri: str, user: dict) -> Iterator[Provider]:
    fake = Provider(redirect_uri, user)

    class Handler(BaseHTTPRequestHandler):
        def json_response(self, body: dict, status: int = 200) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            request = urlsplit(self.path)
            if request.path == "/authorize":
                values = parse_qs(request.query)
                fake.authorize.append(values)
                if values.get("redirect_uri") != [fake.redirect_uri] or not values.get("state"):
                    self.json_response({"error": "invalid_request"}, 400)
                    return
                params = {"state": values["state"][0]}
                if fake.outcome == "cancel":
                    params["error"] = "access_denied"
                else:
                    params["code"] = "fake-code"
                self.send_response(302)
                self.send_header("Location", f"{fake.redirect_uri}?{urlencode(params)}")
                self.end_headers()
            elif request.path == "/.well-known/openid-configuration":
                self.json_response(
                    {
                        "issuer": fake.url,
                        "authorization_endpoint": f"{fake.url}/authorize",
                        "token_endpoint": f"{fake.url}/token",
                        "userinfo_endpoint": f"{fake.url}/userinfo",
                    }
                )
            elif request.path in ("/users/@me", "/users", "/userinfo"):
                if self.headers.get("Authorization") != "Bearer fake-login-token":
                    self.json_response({"error": "invalid_token"}, 401)
                else:
                    self.json_response({"data": [fake.user]} if request.path == "/users" else fake.user)
            else:
                self.json_response({"error": "not_found"}, 404)

        def do_POST(self) -> None:
            if self.path != "/token":
                self.json_response({"error": "not_found"}, 404)
                return
            values = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            fake.exchanges.append(values)
            if fake.outcome == "fail" or values.get("code") != ["fake-code"]:
                self.json_response({"error": "invalid_grant"}, 400)
            else:
                self.json_response(
                    {
                        "access_token": "fake-login-token",
                        "refresh_token": "fake-refresh-token",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    }
                )

        def log_message(self, *_args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        fake.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True, name="e2e-oauth")
        thread.start()
        try:
            yield fake
        finally:
            server.shutdown()
            thread.join(timeout=5)
