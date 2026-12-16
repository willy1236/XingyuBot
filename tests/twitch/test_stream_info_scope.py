"""C-08：`channel:manage:broadcast` 權限的判斷。新權限單獨放在 `STREAM_INFO_SCOPES`，不影響既有頻道的狀態判定與營運入口。"""

from datetime import UTC, datetime, timedelta

from starlib.database import OAuthToken
from starlib.twitch_tokens import ENABLE_SCOPES, missing_scopes, token_state
from tests.twitch.test_channel_health import (
    twitch,  # noqa: F401 (fixture)
)


def token(scope):
    return OAuthToken(
        user_id="1",
        client_credential_id=1,
        access_token="a",
        refresh_token="r",
        scope=list(scope),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def test_缺改標題權限的既有頻道不算_scope_missing():
    old = token(ENABLE_SCOPES)
    assert missing_scopes(old) == []
    assert token_state(old) == "ok"
