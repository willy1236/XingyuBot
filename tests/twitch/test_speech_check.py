"""starlib.twitch_speech_check：變數代入與頻道 AutoMod 檢查（mock Twitch Helix）。"""

import asyncio

import httpx
import pytest

from starlib import twitch_speech_check as check
from starlib.twitch_tokens import TokenInvalid

TWITCH_ID = 2000000031


class FakeHelix:
    """記錄收到的請求，依 handler 回應。"""

    def __init__(self, monkeypatch, handler):
        self.requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        real = httpx.AsyncClient
        monkeypatch.setattr(check.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw))


def permitted(value: bool):
    return lambda request: httpx.Response(200, json={"data": [{"msg_id": "1", "is_permitted": value}]})


async def credentials(twitch_id: int):
    return "token-1", "client-1"


def run(coro):
    return asyncio.run(coro)


def test_被擋下的模板回_blocked(monkeypatch):
    FakeHelix(monkeypatch, permitted(False))
    assert run(check.check_template(TWITCH_ID, "bad", get_credentials=credentials)) == "blocked"


@pytest.mark.parametrize("status", [429])
def test_Twitch_回錯誤或超出限制回_unavailable(monkeypatch, status):
    FakeHelix(monkeypatch, lambda request: httpx.Response(status, json={"message": "x"}))
    assert run(check.check_text(TWITCH_ID, "x", get_credentials=credentials)) == "unavailable"


def test_拿不到_token_回_unavailable_且不打_API(monkeypatch):
    helix = FakeHelix(monkeypatch, permitted(True))

    async def invalid(twitch_id: int):
        return TokenInvalid("revoked")

    assert run(check.check_text(TWITCH_ID, "x", get_credentials=invalid)) == "unavailable"
    assert helix.requests == []
