"""C-09 實況資訊端點的邊界：沒有變動、長度上限、Twitch 失敗。驗收情境見 test_channel_stream_info.py。"""

import pytest

from tests.dashboard.test_channel_stream_info import (  # noqa: F401 (fixtures)
    MINECRAFT,
    NEW_TITLE,
    OLD_GAME,
    OLD_TITLE,
    audit_entries,
    channel_id,
    host,
    save,
    twitch,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


def test_只改標題時只送標題_紀錄只有標題變動(host, twitch):
    assert host.put("stream-info", json={"title": NEW_TITLE}).is_success

    assert twitch.patches() == [{"broadcaster_id": twitch.requests[-2][2]["broadcaster_id"], "title": NEW_TITLE}]
    (entry,) = audit_entries(host)
    assert entry["before"]["title"] == OLD_TITLE and entry["after"]["title"] == NEW_TITLE
    assert entry["before"]["game_id"] == entry["after"]["game_id"] == OLD_GAME[0]


def test_category_update_preserves_unchanged_title_with_whitespace(host, twitch):
    original_title = f" {OLD_TITLE} "
    twitch.title = original_title

    assert save(host, title=original_title).is_success
    assert "title" not in twitch.patches()[0]
    assert twitch.title == original_title
