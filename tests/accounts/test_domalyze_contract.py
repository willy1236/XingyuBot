"""登出事件的完整格式、析域 session 一定帶 sid、userinfo 帶 access token（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

from uuid import uuid4

import httpx2
import pytest

from starServer.dashboard import domalyze_login
from starServer.dashboard.session import create_session
from tests.accounts.oidc_helpers import (  # noqa: F401  server 是 fixture
    alive,
    callback,
    deliver,
    event_headers,
    link,
    login,
    new_client,
    server,
    session_rows,
    set_claims,
    set_header,
)
from tests.helpers.auth_server import SESSION_REVOKED, ec_key, sign

MISSING = object()


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        pytest.param("iat", MISSING, id="no-iat"),
        pytest.param("iat", "1700000000", id="iat-not-number"),
        pytest.param("iat", True, id="iat-bool"),
        pytest.param("jti", MISSING, id="no-jti"),
        pytest.param("jti", "", id="empty-jti"),
        pytest.param("jti", 7, id="jti-not-string"),
        pytest.param("events", {SESSION_REVOKED: None}, id="event-value-null"),
        pytest.param("events", {SESSION_REVOKED: []}, id="event-value-not-object"),
    ],
)
def test_malformed_revocation_is_rejected_without_revoking(server, claim, value):
    client, sid = login(server)
    claims = set_claims(server, sid)
    if value is MISSING:
        del claims[claim]
    else:
        claims[claim] = value

    res = deliver(sign(set_header(), claims, ec_key()), event_headers())

    assert res.status_code == 400, res.text
    assert alive(client)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"via_domalyze": True}, id="domalyze-without-sid"),
        pytest.param({"oidc_sid": "sid"}, id="sid-without-domalyze"),
    ],
)
def test_domalyze_session_and_sid_come_together(server, kwargs):
    account_id = uuid4()

    with pytest.raises(ValueError, match="sid"):
        create_session("9190000000000014", "n", None, account_id=account_id, **kwargs)

    assert session_rows(account_id) == []


class Recording(httpx2.AsyncHTTPTransport):
    def __init__(self):
        super().__init__()
        self.requests: list[httpx2.Request] = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await super().handle_async_request(request)


def test_userinfo_is_called_with_the_access_token(server, monkeypatch):
    transport = Recording()
    monkeypatch.setattr(domalyze_login, "_http_transport", transport)
    link(server)

    callback(new_client(), server)

    [userinfo] = [r for r in transport.requests if r.url.path == "/userinfo"]
    assert userinfo.headers["authorization"] == "Bearer at"
