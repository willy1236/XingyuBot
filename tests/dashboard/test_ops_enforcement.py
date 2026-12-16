"""C-06：bot owner 在營運入口查看各頻道的執法紀錄。"""

import pytest

from starlib.database import TwitchEnforcementLog
from starlib.utils import nowtz
from tests.dashboard.test_ops import (
    BASE,
    CHANNEL_ID,
    _clean_channels,  # noqa: F401 (autouse fixture)
    add_channel,
    client_for,
    owner,  # noqa: F401 (fixture)
    spy,  # noqa: F401 (fixture)
)
from tests.helpers.dashboard_auth import make_session, make_twitch_session

pytestmark = pytest.mark.usefixtures("dashboard_env")


def log_row(repo, twitch_id, **fields):
    values = {
        "twitch_id": twitch_id,
        "at": nowtz(),
        "user_id": 2000000971,
        "user_login": "alice",
        "user_name": "Alice",
        "filter": "link",
        "strike": 1,
        "action": "timeout",
        "duration": 600,
        "message": "abc.com",
        "status": "ok",
    }
    repo.add(TwitchEnforcementLog(**{**values, **fields}))
    repo.session.flush()


def test_不是_bot_owner_看不到(repo, spy):
    add_channel(repo)
    log_row(repo, CHANNEL_ID)
    spy.owners.clear()

    discord = client_for(make_session(repo)).get(f"{BASE}/{CHANNEL_ID}/enforcement")
    twitch = client_for(make_twitch_session(repo)).get(f"{BASE}/{CHANNEL_ID}/enforcement")

    assert [(r.status_code, r.json().get("error")) for r in (discord, twitch)] == [(403, "not_bot_owner")] * 2
