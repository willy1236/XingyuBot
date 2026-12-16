"""starlib.twitch_event_responses：預設文字、驗證與寫入（真實 PostgreSQL，綁外層交易，測完 rollback）。"""

import pytest

from starlib import twitch_audit
from starlib import twitch_event_responses as responses
from starlib.messaging import cache_invalidation
from starlib.twitch_audit import AuditActor, list_changes
from starlib.twitch_event_responses import EventResponseInvalid

TWITCH_ID = 2000000071
ACTOR = AuditActor("twitch", "1", "streamer")


@pytest.fixture(autouse=True)
def _env(monkeypatch, repo):
    monkeypatch.setattr(responses, "sqldb", repo)
    monkeypatch.setattr(twitch_audit, "sqldb", repo)
    invalidated: list[tuple[str, str | None]] = []
    monkeypatch.setattr(cache_invalidation, "invalidate", lambda cache, key=None, **_: invalidated.append((cache, key)))
    return invalidated


@pytest.fixture
def invalidated(_env):
    return _env


def save(kind="follow", enabled=True, template="歡迎 {user}", verify=None):
    return responses.save(TWITCH_ID, ACTOR, "dashboard", kind, enabled, template, verify)


def by_kind():
    return {r.kind: r for r in responses.list_responses(TWITCH_ID)}


def test_新增自訂文字後有紀錄並通知_bot(invalidated):
    result = save()
    assert (result.enabled, result.template, result.is_default) == (True, "歡迎 {user}", False)
    assert by_kind()["follow"].template == "歡迎 {user}"
    [entry] = list_changes(TWITCH_ID)
    assert (entry.action, entry.target_kind, entry.target_key, entry.source) == (
        "create",
        "event_response",
        "follow",
        "dashboard",
    )
    assert entry.before is None and entry.after == {"enabled": True, "template": "歡迎 {user}"}
    assert invalidated == [("twitch_event_response", str(TWITCH_ID))]


@pytest.mark.parametrize("template", ["a" * 501])
def test_文字不合法(template):
    with pytest.raises(EventResponseInvalid) as exc:
        save(template=template)
    assert exc.value.field == "template"
    assert list_changes(TWITCH_ID) == []


def test_各頻道互不影響():
    save()
    assert not responses.list_responses(TWITCH_ID + 1)[1].enabled
