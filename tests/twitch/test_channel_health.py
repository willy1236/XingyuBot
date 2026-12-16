"""starServer.dashboard.channel_health：頻道的權限問題與暫停的功能（mock Twitch Helix、bot RPC 與 token）。"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from starlib import twitch_speech_check
from starlib.database import TwitchBotJoinChannel
from starlib.twitch_tokens import TokenInvalid
from starServer.dashboard import channel_activation, twitch_control
from starServer.dashboard import channel_health as health
from starServer.dashboard.channel_health import ChannelHealth
from starServer.dashboard.twitch_control import BotOffline, ChannelStatus, SubscriptionStatus

TWITCH_ID = 777
BOT_ID = "42"
CHAT_MODERATION_FEATURES = {"chat_moderation", "permit", "enforcement_lift", "blocked_terms"}
ALL_FEATURES = {f.code for f in health.FEATURES}


def run(coro):
    return asyncio.run(coro)


def status(joined=True, ok=(), failed=(), pending=False) -> ChannelStatus:
    return ChannelStatus(joined=joined, subscriptions=SubscriptionStatus(list(ok), list(failed), pending))


class FakeTwitch:
    """依路徑回應的 Twitch：預設一切正常（授權有效、bot 是 mod、沒被 ban 或封鎖、bot 在聊天室）。"""

    def __init__(self, monkeypatch, row_state="enabled", banned_at=None):
        self.requests: list[httpx.Request] = []
        self.scopes = list(channel_activation.ENABLE_SCOPES)
        self.validate = lambda: httpx.Response(200, json={"scopes": self.scopes})
        self.moderators = lambda: httpx.Response(200, json={"data": [{"user_id": BOT_ID}]})
        self.banned = lambda: httpx.Response(200, json={"data": []})
        self.blocks = lambda page: httpx.Response(200, json={"data": [], "pagination": {}})
        self.token: str | TokenInvalid = "token-1"
        self.bot_status: ChannelStatus | BotOffline | Exception = status()

        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            url = str(request.url).split("?")[0]
            if url == health.VALIDATE_URL:
                return self.validate()
            if url == health.MODERATORS_URL:
                return self.moderators()
            if url == health.BANNED_URL:
                return self.banned()
            if url == health.BLOCKS_URL:
                return self.blocks(request.url.params.get("after"))
            raise AssertionError(f"未預期的請求 {url}")

        real = httpx.AsyncClient
        monkeypatch.setattr(
            health.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
        )

        async def run_db(fn):
            return fn()

        async def broadcaster_token(twitch_id):
            return self.token

        async def channel_status(twitch_id):
            if isinstance(self.bot_status, Exception):
                raise self.bot_status
            return self.bot_status

        monkeypatch.setattr(health, "run_db", run_db)
        monkeypatch.setattr(health, "bot_user_id_blocking", lambda: BOT_ID)
        monkeypatch.setattr(
            health,
            "sqldb",
            SimpleNamespace(get=lambda model, key: SimpleNamespace(state=row_state, banned_at=banned_at)),
        )
        monkeypatch.setattr(twitch_speech_check, "broadcaster_client_id_blocking", lambda: "client-1")
        monkeypatch.setattr(twitch_control, "broadcaster_token", broadcaster_token)
        monkeypatch.setattr(twitch_control, "channel_status", channel_status)

    def paths(self) -> list[str]:
        return [str(r.url).split("?")[0] for r in self.requests]


@pytest.fixture
def twitch(monkeypatch):
    return FakeTwitch(monkeypatch)


@pytest.mark.parametrize("row_state", ["disabled"])
def test_未啟用與已停用不打任何_Twitch_或_bot(monkeypatch, row_state):
    fake = FakeTwitch(monkeypatch, row_state)
    assert run(health.channel_health(TWITCH_ID)) == ChannelHealth(row_state)
    assert fake.requests == []


@pytest.mark.parametrize("row_state", ["enabled"])
def test_已停權不打任何_Twitch_或_bot_也不看_state(monkeypatch, row_state):
    fake = FakeTwitch(monkeypatch, row_state, banned_at=object())
    assert run(health.channel_health(TWITCH_ID)) == ChannelHealth("banned")
    assert fake.requests == []


class TestNotMod:
    def test_拿掉bot的mod會暫停聊天室管理功能_恢復mod後清單清空(self, twitch, monkeypatch, repo):
        repo.add(TwitchBotJoinChannel(twitch_id=TWITCH_ID, state="enabled"))
        monkeypatch.setattr(health, "sqldb", repo)
        twitch.moderators = lambda: httpx.Response(200, json={"data": []})
        paused = run(health.channel_health(TWITCH_ID))

        twitch.moderators = lambda: httpx.Response(200, json={"data": [{"user_id": BOT_ID}]})
        repaired = run(health.channel_health(TWITCH_ID))

        assert (paused.state, paused.issues) == ("partial", ("not_mod",))
        assert CHAT_MODERATION_FEATURES <= set(paused.paused_features)
        assert repaired == ChannelHealth("enabled")


class TestTokenInvalid:
    @pytest.mark.parametrize("reason", ["revoked"])
    def test_沒有或撤銷的授權暫停全部功能且不打_Twitch(self, twitch, reason):
        twitch.token = TokenInvalid(reason)
        result = run(health.channel_health(TWITCH_ID))
        assert result == ChannelHealth("partial", ("token_invalid",), tuple(f.code for f in health.FEATURES))
        assert set(result.paused_features) == ALL_FEATURES
        assert twitch.requests == []


class TestBotBanned:
    def test_被_ban(self, twitch):
        twitch.banned = lambda: httpx.Response(200, json={"data": [{"user_id": BOT_ID}]})
        result = run(health.channel_health(TWITCH_ID))
        assert result.issues == ("bot_banned",) and set(result.paused_features) == ALL_FEATURES


class TestMalformedResponses:
    """Twitch 的某個回應格式不符時，只略過那一項，其他項目照常判定。"""

    def test_封鎖名單格式不符_仍判出_not_mod(self, twitch):
        twitch.blocks = lambda page: httpx.Response(200, text="<html>not json</html>")
        twitch.moderators = lambda: httpx.Response(200, json={"data": []})
        assert run(health.channel_health(TWITCH_ID)).issues == ("not_mod",)


class TestTimeout:
    def test_Twitch_判定逾時就略過_bot_狀態照常(self, twitch, monkeypatch):
        async def slow(twitch_id):
            await asyncio.sleep(5)
            return "token-1"

        monkeypatch.setattr(twitch_control, "broadcaster_token", slow)
        monkeypatch.setattr(health, "ACCESS_TIMEOUT", 0.05)
        twitch.bot_status = BotOffline()
        assert run(health.channel_health(TWITCH_ID)) == ChannelHealth("enabled", ("bot_offline",))


class TestBotStatus:
    def test_離線時只列_bot_離線_不暫停任何功能_也不誤判權限(self, twitch):
        twitch.bot_status = BotOffline()
        assert run(health.channel_health(TWITCH_ID)) == ChannelHealth("enabled", ("bot_offline",))
