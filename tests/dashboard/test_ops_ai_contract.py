"""ops console AI 端點的前後端契約：回應欄位要等於 domalyze_frontend 的型別（`lib/dashboard-ops-ai*.ts`），
寫入後 bot 讀的記憶體要與 DB 一致。

改欄位時兩邊一起改。`quota`、`log`、`safety_events`、`memory` 換成 `repo`，測完 rollback。
"""

from __future__ import annotations

import pytest

from starlib.ai_chat import access
from tests.dashboard.test_ops_ai_edges import BASE, GUILD, TEXT, USER, bot, owner  # noqa: F401  pytest fixtures

pytestmark = pytest.mark.usefixtures("dashboard_env")


@pytest.mark.parametrize("on", [False], ids=["clear"])
def test_writes_leave_memory_matching_db(owner, on):  # noqa: F811
    """端點回應後，bot 讀到的狀態就是重啟後從 DB 讀到的狀態。"""

    def state() -> tuple[bool, bool, bool]:
        return access.guild_enabled(GUILD), access.channel_enabled(TEXT), access.user_blocked(USER)

    def write(flag: bool) -> None:
        owner.put(f"{BASE}/guilds/{GUILD}", json={"enabled": flag})
        owner.put(f"{BASE}/guilds/{GUILD}/channels/{TEXT}", json={"enabled": not flag})
        owner.request("PUT" if flag else "DELETE", f"{BASE}/blocks/{USER}", json={})

    write(True)
    if not on:
        write(False)
    served = state()

    access.load()

    assert served == state() == (on, not on, on)
