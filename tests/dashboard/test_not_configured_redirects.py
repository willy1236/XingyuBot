"""後台的整頁跳轉入口缺憑證時導回前端頁面帶 notice，不回 JSON、不送 Sentry。"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from starlib.database import APIType
from starlib.exceptions import FeatureNotConfiguredError
from starServer import bot_website
from starServer.dashboard import auth, channel_activation, twitch_login
from tests.helpers.dashboard_auth import FRONTEND, STATE, encode_cookie, set_cookies

pytestmark = pytest.mark.usefixtures("dashboard_env")

NEXT = "/dashboard/guilds/1"
CHANNEL = "123"
LOGIN_PAGE = f"{FRONTEND}/dashboard-login?{urlencode({'notice': 'feature_not_configured', 'next': NEXT})}"
CHANNEL_PAGE = f"{FRONTEND}/dashboard/twitch/{CHANNEL}?notice=feature_not_configured"
ENTRY_QUERY = {"next": NEXT, "origin": FRONTEND}


class Unconfigured:
    """讀任何欄位都拋未設定：代表缺憑證的 lazy 代理。"""

    def __getattr__(self, name):
        raise FeatureNotConfiguredError(APIType.Discord, 4)


@pytest.fixture
def reported(monkeypatch):
    sent = Mock()
    for module in (auth, twitch_login, channel_activation, bot_website):
        monkeypatch.setattr(module, "capture_exception_safe", sent)
    return sent


@pytest.fixture
def site(monkeypatch, reported) -> TestClient:
    for module, api_type, seq in ((auth, APIType.Discord, 4), (twitch_login, APIType.Twitch, 3)):
        missing = Mock(side_effect=FeatureNotConfiguredError(api_type, seq))
        monkeypatch.setattr(module, "_oauth_client_cache", None)
        monkeypatch.setattr(module, "sqldb", Mock(get_oauth_client=missing))
    monkeypatch.setattr(bot_website, "discord_oauth_client", Unconfigured())
    monkeypatch.setattr(channel_activation, "lookup_followed_session", AsyncMock(return_value=object()))
    monkeypatch.setattr(channel_activation, "_owner_redirect", AsyncMock(return_value=None))
    monkeypatch.setattr(channel_activation, "_is_banned", lambda _: False)
    return TestClient(bot_website.app, base_url="https://testserver", follow_redirects=False)


def assert_redirect(response, location):
    assert response.status_code in (303, 307), response.text
    assert response.headers["location"] == location


@pytest.mark.parametrize(
    ("path", "params", "location"),
    [
        ("/to/dashboard-login", ENTRY_QUERY, LOGIN_PAGE),
        ("/to/dashboard-twitch-login", ENTRY_QUERY, LOGIN_PAGE),
        ("/to/dashboard-twitch-enable", {"channel": CHANNEL, "origin": FRONTEND}, CHANNEL_PAGE),
        ("/to/discordbot", {"origin": FRONTEND}, f"{FRONTEND}/dashboard/guilds?notice=feature_not_configured"),
    ],
    ids=["discord_login", "twitch_login", "twitch_enable", "discord_invite"],
)
def test_entry_redirects_to_frontend(site, reported, path, params, location):
    assert_redirect(site.get(path, params=params), location)
    reported.assert_not_called()


@pytest.mark.parametrize(
    ("path", "cookie_name", "cookie", "location"),
    [
        ("/oauth/discord", "dashboard_oauth", {"purpose": "login"}, LOGIN_PAGE),
        ("/oauth/twitch", "dashboard_twitch_oauth", {"purpose": "login"}, LOGIN_PAGE),
        ("/oauth/twitch", "dashboard_twitch_oauth", {"purpose": "enable"}, CHANNEL_PAGE),
    ],
    ids=["discord_login", "twitch_login", "twitch_enable"],
)
def test_callback_redirects_and_clears_oauth_cookie(site, reported, monkeypatch, path, cookie_name, cookie, location):
    # 啟用的 cookie 另帶頻道 ID，helper 沒有這個欄位
    if cookie["purpose"] == "enable":
        monkeypatch.setattr(
            twitch_login,
            "decode_cookie",
            lambda _: auth.OAuthCookie(
                state=STATE, purpose="enable", next="/dashboard", origin=FRONTEND, channel_id=CHANNEL
            ),
        )
    site.cookies.set(cookie_name, encode_cookie(next=NEXT, **cookie))

    response = site.get(path, params={"code": "c", "state": STATE})

    assert_redirect(response, location)
    assert any(c.startswith(f'{cookie_name}="";') for c in set_cookies(response))
    reported.assert_not_called()


def test_invite_without_origin_is_not_a_dashboard_entry(site):
    response = site.get("/to/discordbot")

    assert (response.status_code, response.json()) == (503, {"error": "feature_not_configured"})
