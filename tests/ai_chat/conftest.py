"""AI 對話測試的 fixture：開放伺服器、定時通知頻道資料列、替換 reply_agent 的模型。

伺服器開關與定時通知判斷都走卡上的公開函式與真的測試資料庫（不是 `repo` 的外層交易），
因為 bot 端模組讀的是全域 `sqldb`；fixture 結束時自己清掉寫入的資料。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, text

from starlib import sqldb
from starlib.database import NotifyChannel, NotifyChannelType
from tests.ai_chat.fakes import ModelSpy, make_bot


@pytest.fixture
def bot():
    return make_bot()


@pytest.fixture
def enable_ai():
    """`enable_ai(guild_id)`：以 `access.set_guild_enabled` 開放該伺服器，測試結束關回去。"""
    from starlib.ai_chat import access

    enabled: list[int] = []

    def _enable(guild_id: int) -> None:
        access.set_guild_enabled(guild_id, True)
        enabled.append(guild_id)

    yield _enable
    for guild_id in enabled:
        access.set_guild_enabled(guild_id, False)


@pytest.fixture
def notify_channel_rows():
    """`add(guild_id, notify_type, channel_id)`：寫入一列頻道通知設定，測試結束刪除。"""
    table = NotifyChannel.__table__  # pyright: ignore[reportAttributeAccessIssue]
    guilds: set[int] = set()

    def add(guild_id: int, notify_type: NotifyChannelType, channel_id: int) -> None:
        with sqldb.engine.begin() as conn:
            conn.execute(
                table.insert().values(
                    guild_id=guild_id, notify_type=int(notify_type), channel_id=channel_id, role_id=None, message=None
                )
            )
        guilds.add(guild_id)

    yield add
    if guilds:
        with sqldb.engine.begin() as conn:
            conn.execute(delete(table).where(table.c.guild_id.in_(guilds)))


@pytest.fixture
def model():
    """把 `reply_agent` 的模型換成 FunctionModel；測試改 `model.reply`／`model.error` 決定回應。"""
    from starDiscord.ai_chat.agent import reply_agent

    spy = ModelSpy()
    with reply_agent.override(model=spy.model):
        yield spy


# ── A-03：頻道開關與封鎖 ──────────────────────────────────


@pytest.fixture
def disable_channel():
    """`disable_channel(guild_id, channel_id)`：以 `access.set_channel_enabled` 關閉頻道，測試結束開回去。"""
    from starlib.ai_chat import access

    disabled: list[tuple[int, int]] = []

    def _disable(guild_id: int, channel_id: int) -> None:
        access.set_channel_enabled(guild_id, channel_id, False)
        disabled.append((guild_id, channel_id))

    yield _disable
    for guild_id, channel_id in disabled:
        access.set_channel_enabled(guild_id, channel_id, True)


@pytest.fixture
def block_user():
    """`block_user(user_id)`：以 `access.set_blocked` 封鎖成員，測試結束解除。"""
    from starlib.ai_chat import access

    blocked: list[int] = []

    def _block(user_id: int) -> None:
        access.set_blocked(user_id, True)
        blocked.append(user_id)

    yield _block
    for user_id in blocked:
        access.set_blocked(user_id, False)


# ── A-04：告知 ────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _notices_off(request, monkeypatch):
    """A-04 實作 `take_notices` 後，每位新成員的第一次回覆都會附告知；A-02 的測試比對完整回覆文字，
    所以預設把告知關掉。要測真的告知時請求 `real_notices`。"""
    if "real_notices" in request.fixturenames:
        return
    from starlib.ai_chat import notices

    monkeypatch.setattr(notices, "take_notices", lambda user_id, candidates: [])


@pytest.fixture
def real_notices():
    """用真的 `take_notices`（真的測試資料庫）；把用到的成員 ID 加進回傳的串列，測試結束刪掉他們的告知紀錄。"""
    users: list[int] = []
    yield users
    if users:
        with sqldb.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM ai_chat.ai_member_notice WHERE user_id = ANY(:ids)"),
                {"ids": users},
            )
