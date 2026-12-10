"""寫入服務的 DB 與 YouTube 訂閱不佔事件迴圈的預設 executor，訂閱塞住時 DB 寫入照常完成。"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from starDiscord.setting_changes import community
from starlib.database import NotifyCommunityType as N
from starlib.database import PlatformType as P
from starlib.notify_fields import community_spec
from starlib.notify_settings import AccountInfo

YOUTUBE = community_spec(N.Youtube)
ACCOUNT = AccountInfo(P.Google, "UCaaaaaaaaaaaaaaaaaaaaaa", "頻道", "@chan")


@pytest.fixture
def release(monkeypatch):
    """訂閱一律卡住直到測試放行；DB 與欄位驗證換成假的。"""
    gate = threading.Event()
    monkeypatch.setattr(community, "fields_problem", lambda *a: None)
    monkeypatch.setattr(community.notify_settings, "add_notifies", lambda *a: None)
    monkeypatch.setattr(community.notify_settings, "ensure_youtube_push", lambda *a: gate.wait(10) and "ok")
    monkeypatch.setattr(community.sqldb, "delete_notify_community_if", lambda *a: 1)
    yield gate
    gate.set()


def test_default_executor_is_not_used(release):
    async def main():
        default = ThreadPoolExecutor(1)
        asyncio.get_running_loop().set_default_executor(default)
        default.submit(release.wait, 10)
        guild = SimpleNamespace(id=1)
        # 訂閱步驟卡住的數量超過訂閱 executor 的大小
        pushes = [asyncio.create_task(community.create(guild, ACCOUNT, [YOUTUBE], {"channel_id": 2})) for _ in range(8)]
        await asyncio.wait_for(community.remove(guild, YOUTUBE, ACCOUNT.id, {"channel_id": 2}), 3)
        release.set()
        await asyncio.wait_for(asyncio.gather(*pushes), 3)

    asyncio.run(main())
