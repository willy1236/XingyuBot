"""starServer.dashboard.twitch_control：web 端呼叫 Twitch bot 的 RPC 與快取失效。"""

import asyncio
import concurrent.futures
from unittest.mock import MagicMock

import pytest

from starlib.messaging import rpc
from starServer.dashboard import twitch_control as control
from starServer.dashboard.twitch_control import BotOffline, SyncResult

TWITCH_ID = 900000000000000001


def future(*, result=None, exception=None) -> concurrent.futures.Future:
    done = concurrent.futures.Future()
    if exception is not None:
        done.set_exception(exception)
    else:
        done.set_result(result)
    return done


@pytest.fixture
def request_mock(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(control.rpc, "request", mock)
    return mock


def run(coro):
    return asyncio.run(coro)


def test_sync_sends_twitch_id_to_twitch_service(request_mock):
    request_mock.return_value = future(result={"accepted": True, "joined": True})

    assert run(control.sync_channel(TWITCH_ID)) == SyncResult(joined=True)
    request_mock.assert_called_once_with("twitch", "channel.sync", {"twitch_id": TWITCH_ID})


def test_sync_reports_bot_offline_instead_of_raising(request_mock):
    request_mock.return_value = future(exception=rpc.RpcUnavailable("沒有回應"))
    assert run(control.sync_channel(TWITCH_ID)) == BotOffline()


@pytest.mark.parametrize("cache", ["twitch_cmd"])
def test_invalidate_uses_twitch_id_string_as_key(monkeypatch, cache):
    mock = MagicMock()
    monkeypatch.setattr(control.cache_invalidation, "invalidate", mock)

    control.invalidate(cache, TWITCH_ID)

    mock.assert_called_once_with(cache, str(TWITCH_ID))
