"""starlib.twitch_commands：自訂指令的驗證與寫入（真實 PostgreSQL，綁外層交易，測完 rollback）。"""

import pytest

from starlib import twitch_audit, twitch_commands
from starlib.messaging import cache_invalidation
from starlib.twitch_audit import AuditActor, list_changes
from starlib.twitch_commands import CommandFields, CommandInvalid

TWITCH_ID = 2000000061
ACTOR = AuditActor("twitch", "1", "streamer")


@pytest.fixture(autouse=True)
def _env(monkeypatch, repo):
    monkeypatch.setattr(twitch_commands, "sqldb", repo)
    monkeypatch.setattr(twitch_audit, "sqldb", repo)
    invalidated: list[tuple[str, str | None]] = []
    monkeypatch.setattr(cache_invalidation, "invalidate", lambda cache, key=None, **_: invalidated.append((cache, key)))
    return invalidated


@pytest.fixture
def invalidated(_env):
    return _env


def make(name="hi", **kwargs):
    kwargs.setdefault("response", "hello")
    return twitch_commands.create(TWITCH_ID, ACTOR, "dashboard", name, CommandFields(**kwargs))


def test_新增後有紀錄_有預設值_並通知_bot(invalidated):
    row = make("!Hi")
    assert row.name == "hi"
    assert (row.aliases, row.enabled, row.global_cooldown, row.user_cooldown) == ([], True, 30, 0)
    assert (row.permission, row.use_count) == ("everyone", 0)
    [entry] = list_changes(TWITCH_ID)
    assert (entry.action, entry.target_kind, entry.target_key, entry.source) == ("create", "command", "hi", "dashboard")
    assert entry.before is None and entry.after["response"] == "hello"
    assert invalidated == [("twitch_cmd", str(TWITCH_ID))]


@pytest.mark.parametrize(
    ("name", "fields", "field"),
    [
        ("a b", {}, "name"),
        ("hi", {"global_cooldown": 3601}, "global_cooldown"),
    ],
)
def test_格式與範圍不合法(name, fields, field):
    with pytest.raises(CommandInvalid) as e:
        make(name, **fields)
    assert e.value.field == field
    assert list_changes(TWITCH_ID) == []


@pytest.mark.parametrize(
    ("name", "aliases", "field"),
    [
        ("hi", (), "name"),  # 名稱撞名稱
    ],
)
def test_重複與內建指令同名被拒絕且不覆蓋(name, aliases, field):
    make("hi", aliases=("h",))
    with pytest.raises(CommandInvalid) as e:
        make(name, aliases=aliases)
    assert e.value.field == field
    assert [c.name for c in twitch_commands.list_commands(TWITCH_ID)] == ["hi"]
    assert len(list_changes(TWITCH_ID)) == 1


def test_編輯保留使用次數並記前後(repo):
    make("hi")
    repo.increment_twitch_cmd_use_count(TWITCH_ID, "hi")
    row = twitch_commands.update(
        TWITCH_ID, ACTOR, "dashboard", "hi", "hi", CommandFields("bye", enabled=False, permission="mod")
    )
    assert (row.response, row.enabled, row.permission, row.use_count) == ("bye", False, "mod", 1)
    entry = list_changes(TWITCH_ID)[0]
    assert (entry.action, entry.before["response"], entry.after["response"]) == ("update", "hello", "bye")


def test_刪除整個指令連別名(invalidated):
    make("hi", aliases=("h",))
    invalidated.clear()
    twitch_commands.delete(TWITCH_ID, ACTOR, "dashboard", "hi")
    assert twitch_commands.find(TWITCH_ID, "h") is None
    entry = list_changes(TWITCH_ID)[0]
    assert (entry.action, entry.after, entry.before["aliases"]) == ("delete", None, ["h"])
    assert invalidated == [("twitch_cmd", str(TWITCH_ID))]


def test_別的頻道的指令互不影響():
    make("hi")
    twitch_commands.create(TWITCH_ID + 1, ACTOR, "chat", "hi", CommandFields("x"))
    assert twitch_commands.find(TWITCH_ID + 1, "hi").response == "x"
    assert twitch_commands.find(TWITCH_ID, "hi").response == "hello"
