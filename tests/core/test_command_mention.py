"""指令提及：只有同步過、有 ID 的指令才輸出可點擊的格式，其餘退回純文字。"""

from types import SimpleNamespace

import pytest

from starDiscord.bot import _command_mention


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (SimpleNamespace(mention="</help:9100000000000701>"), "</help:9100000000000701>"),
        (SimpleNamespace(mention="</help:None>"), "/help"),
        (None, "/help"),
    ],
    ids=["synced", "not-synced", "not-registered"],
)
def test_command_mention(command, expected):
    bot = SimpleNamespace(get_application_command=lambda name: command)

    assert _command_mention(bot, "help") == expected
