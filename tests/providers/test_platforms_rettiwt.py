"""CLIInterface 對 rettiwt 錯誤輸出的處理（不呼叫真的 CLI）。"""

import json
from types import SimpleNamespace

import pytest

from starlib.exceptions import APINetworkError
from starlib.providers.social.platforms import CLIInterface

TWITTER_503 = {
    "message": "Request failed with status code 503",
    "details": [{}],
    "name": "TWITTER_ERROR",
    "status": 503,
}


def make_cli(payload: object) -> CLIInterface:
    cli = CLIInterface.__new__(CLIInterface)
    stdout = payload if isinstance(payload, str) else json.dumps(payload)
    cli._run = lambda *a, **k: SimpleNamespace(stdout=stdout)  # pyright: ignore[reportAttributeAccessIssue]
    return cli


@pytest.mark.parametrize("payload", [TWITTER_503])
def test_timeline_upstream_error_returns_none(payload):
    """上游失敗不該被當成 payload 解析，也不該讓 pydantic 拋錯。"""
    assert make_cli(payload).get_user_timeline("123") is None


def test_user_details_upstream_error_strict_raises():
    cli = make_cli(TWITTER_503)

    assert cli.get_user_details("someone") is None
    with pytest.raises(APINetworkError):
        cli.get_user_details("someone", strict=True)
