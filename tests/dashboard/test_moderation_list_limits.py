from tests.dashboard.test_channel_moderation import EDITABLE, channel_id, host, put_filter, settings  # noqa: F401


def test_wildcard_only_blocked_word_returns_422_and_words_field(host):
    (row,) = (entry for entry in settings(host)["filters"] if entry["kind"] == "blocked_word")
    original = {name: row[name] for name in EDITABLE}

    response = put_filter(host, {"params": {"words": ["* *"]}}, kind="blocked_word", original=original)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_field", "field": "words", "reason": "每個禁字至少需要一個非萬用字元"}
