# type: ignore
from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from starlib.providers import base as providers_base
from starlib.providers.social import platforms
from starlib.providers.social.platforms import YoutubePush

# ─── YoutubePush.add_push ─────────────────────────────────────────────────────


def _response(status: int):
    return MagicMock(status_code=status, reason="", text="")


@pytest.fixture
def push(monkeypatch):
    monkeypatch.setattr(platforms.time, "sleep", lambda _: None)
    return YoutubePush()


def test_add_push_retries_until_success(push, monkeypatch):
    request = MagicMock(side_effect=[_response(503), _response(503), _response(202)])
    monkeypatch.setattr(providers_base._session, "request", request)
    assert push.add_push("UC1", "https://cb", "s3cret") is True
    assert request.call_count == 3


def test_add_push_gives_up_without_leaking_secret(push, monkeypatch, caplog):
    request = MagicMock(return_value=_response(503))
    monkeypatch.setattr(providers_base._session, "request", request)
    with caplog.at_level(logging.DEBUG):
        assert push.add_push("UC1", "https://cb", "s3cret") is False
    assert request.call_count == push.push_retries
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert all("s3cret" not in str(r.__dict__) for r in caplog.records)


def test_add_push_does_not_retry_client_error(push, monkeypatch):
    request = MagicMock(return_value=_response(400))
    monkeypatch.setattr(providers_base._session, "request", request)
    assert push.add_push("UC1", "https://cb") is False
    assert request.call_count == 1
