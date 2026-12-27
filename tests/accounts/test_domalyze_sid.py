"""析域登入要驗 ID token 並存下 sid（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

from tests.accounts.oidc_helpers import (  # noqa: F401  server 是 fixture
    ORIGIN,
    callback,
    link,
    login,
    new_client,
    server,
    session_rows,
    stored_sids,
)


@pytest.mark.parametrize("path", ["single", "multi", "discordless"])
def test_login_stores_the_sid_from_the_id_token(server, path):
    _, sid = login(server, path)

    assert stored_sids(server.account_id) == [sid]


def assert_login_refused(client, res, server):
    location = urlparse(res.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{ORIGIN}/dashboard-login", location
    assert parse_qs(location.query).get("notice"), "失敗要帶 notice 回登入頁"
    assert client.cookies.get("dashboard_session") is None
    assert client.cookies.get("dashboard_pick") is None
    assert session_rows(server.account_id) == []


@pytest.mark.parametrize(
    ("mode", "claims"),
    [
        pytest.param("bad_signature", {}, id="bad-signature"),
        pytest.param("unsigned", {}, id="alg-none"),
        pytest.param("missing", {}, id="no-id-token"),
        pytest.param("ok", {"sub": str(uuid4())}, id="sub-differs-from-userinfo"),
        pytest.param("ok", {"sid": None}, id="no-sid"),
        pytest.param("ok", {"sid": ""}, id="empty-sid"),
        pytest.param("ok", {"iss": "https://other-issuer.example.test"}, id="wrong-iss"),
        pytest.param("ok", {"aud": ["some-other-client"]}, id="wrong-aud"),
        pytest.param("ok", {"exp": int(time.time()) - 3600}, id="expired"),
    ],
)
def test_login_fails_when_the_id_token_is_not_acceptable(server, mode, claims):
    link(server)
    server.id_token_mode, server.id_claims = mode, claims
    client = new_client()

    res = callback(client, server)

    assert_login_refused(client, res, server)


@pytest.mark.parametrize("path", ["multi", "discordless"])
def test_every_login_path_refuses_an_id_token_without_sid(server, path):
    link(server, path)
    server.id_claims = {"sid": None}
    client = new_client()

    res = callback(client, server)

    assert_login_refused(client, res, server)
