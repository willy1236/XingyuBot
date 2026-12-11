"""T-04 驗收：缺憑證時，web 對應的端點回 503（`{"error": "feature_not_configured"}`），其他 web 功能照常。

在同一個 process 內用 `TestClient` 打真的 `bot_website.app`，以缺少該憑證的資料庫重新初始化 runtime。
每個缺憑證的案例都附一條「別的端點照常」的對照，確認不是整個 web 都壞了。

不在這裡：後台 `/dashboard/*` 底下的端點遇到缺憑證（目前沒有取用可選憑證的後台端點）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from starlib.database import APIType
from starServer import bot_website
from starServer.dashboard import auth, twitch_login
from tests.helpers.dashboard_auth import STATE, encode_cookie
from tests.runtime.feature_env import Missing

NOT_CONFIGURED = {"error": "feature_not_configured"}
BASIC_AUTH = ("someone", "wrong-password")


@pytest.fixture
def web(monkeypatch) -> TestClient:
    # 後台 Discord／Twitch OAuth client 在 process 內快取；真實的 process 啟動時是空的
    monkeypatch.setattr(auth, "_oauth_client_cache", None)
    monkeypatch.setattr(twitch_login, "_oauth_client_cache", None)
    return TestClient(
        bot_website.app, base_url="https://testserver", follow_redirects=False, raise_server_exceptions=False
    )


def linebot(web: TestClient):
    return web.post("/callback/linebot", content="{}", headers={"X-Line-Signature": "sig"})


def discord_oauth_callback(web: TestClient):
    web.cookies.set("dashboard_oauth", encode_cookie())
    return web.get("/oauth/discord", params={"code": "c", "state": STATE})


def assert_503(response) -> None:
    assert response.status_code == 503, f"{response.status_code} {response.text}"
    assert response.json() == NOT_CONFIGURED


def assert_still_working(response) -> None:
    assert response.status_code < 500 and response.status_code != 503, f"其他端點不該受影響：{response.status_code}"


def test_with_complete_credentials_no_endpoint_answers_503(web):
    responses = {
        "linebot": linebot(web),
        "youtube_push GET": web.get("/youtube_push", params={"hub.challenge": "x"}),
        "youtube_push POST": web.post("/youtube_push", content="<feed/>"),
        "docs": web.get("/docs", auth=BASIC_AUTH),
        "dashboard login": web.get("/to/dashboard-login"),
        "oauth/discord": discord_oauth_callback(web),
    }

    assert {name: r.status_code for name, r in responses.items() if r.status_code == 503} == {}


@pytest.mark.parametrize("missing", [Missing(APIType.Line), Missing(APIType.Google, 5)], ids=["line", "google_seq5"])
def test_linebot_webhook_answers_503_when_line_or_its_google_credential_is_missing(start, web, missing):
    start(missing)

    assert_503(linebot(web))
    assert_still_working(web.get("/keep_alive"))


def test_youtube_push_verification_and_delivery_answer_503_without_websub_config(start, web):
    start(Missing(APIType.Google, 4))

    assert_503(web.get("/youtube_push", params={"hub.challenge": "x"}))
    assert_503(web.post("/youtube_push", content="<feed/>"))
    assert_still_working(web.get("/keep_alive"))
    assert_still_working(linebot(web))


def test_docs_endpoint_answers_503_without_doc_account(start, web):
    start(Missing(APIType.DocAccount))

    assert_503(web.get("/docs", auth=BASIC_AUTH))
    assert_still_working(web.get("/keep_alive"))


def test_dashboard_discord_login_answers_503_without_discord_oauth_but_other_login_works(start, web):
    start(Missing(APIType.Discord, 4))

    assert_503(web.get("/to/dashboard-login"))
    assert_503(discord_oauth_callback(web))
    assert_still_working(web.get("/to/dashboard-twitch-login"))
