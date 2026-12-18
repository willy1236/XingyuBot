"""指令提及：已註冊的指令輸出可點擊的格式，不存在的退回純文字。"""

from types import SimpleNamespace

import pytest

from starDiscord.bot import _command_mention


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (SimpleNamespace(mention="</help:9100000000000701>"), "</help:9100000000000701>"),
        (None, "/help"),
    ],
    ids=["registered", "not-registered"],
)
def test_command_mention(command, expected):
    bot = SimpleNamespace(get_application_command=lambda name: command)

    assert _command_mention(bot, "help") == expected
