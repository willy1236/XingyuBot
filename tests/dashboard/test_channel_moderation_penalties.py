"""C-04：透過後台 API 與聊天室事件驗收處罰設定。"""

import pytest

from starlib.database import TwitchModerationSetting
from tests.dashboard.test_channel_moderation import (
    ALICE,
    BOT,
    EDITABLE,
    channel_id,  # noqa: F401 (fixture)
    configure,  # noqa: F401 (fixture)
    host,  # noqa: F401 (fixture)
    settings,
    start_chat,  # noqa: F401 (fixture)
)

DELETE = {"action": "delete", "duration": None}
BAN = {"action": "ban", "duration": None}
THREE_STAGES = [DELETE, {"action": "timeout", "duration": 10}, {"action": "timeout", "duration": 120}]


def filter_fields(client, kind):
    (row,) = (row for row in settings(client)["filters"] if row["kind"] == kind)
    return {key: row[key] for key in (*EDITABLE, "stages")}


def save(client, endpoint, original, changes):
    return client.put(endpoint, json={"original": original, "values": {**original, **changes}})


@pytest.fixture
def seed_penalties(host, repo, channel_id):
    def seed(**changes):
        current = settings(host)["settings"]
        del current["updated_at"]
        repo.add(TwitchModerationSetting(twitch_id=int(channel_id), **{**current, **changes}))

    return seed


def test_禁字首次直接封禁且連結仍使用頻道預設(host, configure, start_chat, channel_id):
    configure()
    before = filter_fields(host, "blocked_word")
    changes = {"enabled": True, "params": {**before["params"], "words": ["禁字"]}, "stages": [BAN]}
    response = save(host, "moderation/filters/blocked_word", before, changes)
    assert response.is_success, response.text
    assert filter_fields(host, "blocked_word")["stages"] == [BAN]

    chat = start_chat()
    chat.send("這則訊息包含禁字")
    link = chat.send(uid="2000000965", login="bob")

    assert chat.timeouts == [(channel_id, BOT, ALICE, None)]
    assert chat.deletions == [(channel_id, BOT, link.id)]


def test_距上次犯規超過五分鐘回到第一段(seed_penalties, configure, start_chat, channel_id):
    seed_penalties(strike_reset_minutes=5)
    configure()
    chat = start_chat()
    first = chat.send()
    chat.now += 299
    chat.send()
    chat.now += 301
    after_reset = chat.send()

    assert chat.deletions == [(channel_id, BOT, message.id) for message in (first, after_reset)]
    assert chat.timeouts == [(channel_id, BOT, ALICE, 600)]


def test_第三次起一律使用第三段(seed_penalties, configure, start_chat, channel_id):
    seed_penalties(stages=THREE_STAGES)
    configure()
    chat = start_chat()
    first = chat.send()
    for _ in range(4):
        chat.now += 11
        chat.send()

    assert chat.deletions == [(channel_id, BOT, first.id)]
    assert chat.timeouts == [(channel_id, BOT, ALICE, seconds) for seconds in (10, 120, 120, 120)]
