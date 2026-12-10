"""AI 對話測試的 fixture：開放伺服器、定時通知頻道資料列、替換 reply_agent 的模型。

伺服器開關與定時通知判斷都走卡上的公開函式與真的測試資料庫（不是 `repo` 的外層交易），
因為 bot 端模組讀的是全域 `sqldb`；fixture 結束時自己清掉寫入的資料。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, text

from starlib import sqldb
from starlib.database import NotifyChannel, NotifyChannelType
from tests.ai_chat.fakes import ModelSpy, make_bot, patch_seam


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


# ── 後續卡的接縫隔離 ──────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate_later_seams(request, monkeypatch):
    """A-04～A-06 實作的接縫預設換成 A-02 的 no-op 行為，A-02 的測試前提（回覆文字等於模型輸出、不受上限影響、
    prompt 只有 persona）才不會因後續卡上線而失效。要測真的接縫時請求對應的 fixture：
    `real_notices`（告知）、`real_log`（對話紀錄）、`real_quota`（上限與用量）、`real_persona`（伺服器補充說明）。
    A-03 的頻道開關與封鎖只看記憶體，未設定時就是 A-02 的預設，不需要隔離。"""
    from starlib.ai_chat import log, notices, persona, quota

    names = set(request.fixturenames)
    if "real_notices" not in names:
        patch_seam(monkeypatch, notices, "take_notices", lambda user_id, candidates: [])
    if "real_log" not in names:
        patch_seam(monkeypatch, log, "record_exchange", lambda ex: None)
    if "real_quota" not in names:
        patch_seam(monkeypatch, quota, "check", lambda guild_id, user_id: "ok")
        patch_seam(monkeypatch, quota, "check_guild", lambda guild_id: "ok")
        patch_seam(monkeypatch, quota, "record", lambda guild_id, user_id, tokens, *, count_call: None)
        patch_seam(monkeypatch, quota, "record_key_calls", lambda calls: None)
    if "real_persona" not in names:
        # A-05 才新增；system_prompt 經模組全域的 get_supplement 讀補充說明
        monkeypatch.setattr(persona, "get_supplement", lambda guild_id: None, raising=False)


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


@pytest.fixture
def real_log():
    """用真的 `log.record_exchange`；資料的清理由使用的測試負責。"""


@pytest.fixture
def real_quota():
    """用真的 `quota.check`／`check_guild`／`record`；資料與記憶體狀態的還原由使用的測試負責。"""


@pytest.fixture
def real_persona():
    """用真的 `persona.get_supplement`；資料的清理由使用的測試負責。"""


@pytest.fixture(autouse=True)
def _isolate_memory(request, monkeypatch):
    """A-08 的記憶抽取會呼叫模型、`context_for` 會查 DB；預設換回 A-02 的 no-op（不抽取、沒有記憶），
    A-02～A-06 的管線測試才不會打到真的 API 或受記憶內容影響。要測真的記憶時請求 `real_memory`。"""
    if "real_memory" in request.fixturenames:
        return
    from starlib.ai_chat import memory

    async def no_extract(speaker_id, guild_id, text, replied_bot_text):
        return False

    patch_seam(monkeypatch, memory, "extract", no_extract)
    patch_seam(monkeypatch, memory, "context_for", lambda speaker_id, guild_id: None)


@pytest.fixture
def real_memory():
    """用真的 `memory.extract`／`context_for`（真的測試資料庫）；把用到的成員 ID 加進回傳的串列，測試結束刪掉他們的記憶。"""
    from tests.ai_chat.fakes import delete_rows_if_table

    users: list[int] = []
    yield users
    if users:
        delete_rows_if_table(sqldb.engine, "ai_chat.ai_memory", "user_id = ANY(:ids)", {"ids": users})


# ── A-18、A-19：Minecraft 伺服器 ──────────────────────────


@pytest.fixture
def mcsm(monkeypatch):
    """假的 MCSManager：替換 `starlib.mcserver.mcsm_api`，`starlib.mcserver` 的 `monotonic`／`sleep` 換成不真的睡的時鐘。"""
    from starlib import mcserver
    from tests.ai_chat.mcsm_fakes import FAKE_CLOCK, FakeMcsm

    fake = FakeMcsm()
    monkeypatch.setattr(mcserver, "mcsm_api", fake)
    monkeypatch.setattr(mcserver, "monotonic", FAKE_CLOCK.monotonic)
    monkeypatch.setattr(mcserver, "sleep", FAKE_CLOCK.sleep)
    FAKE_CLOCK.sleeps.clear()
    return fake


@pytest.fixture
def mcserver_guild():
    """`mcserver_guild(guild_id)`：把伺服器加進 `starlib.instance.mcserver_guilds`（就地修改同一個 list），測試結束移除。"""
    from starlib.instance import mcserver_guilds

    added: list[int] = []

    def _add(guild_id: int) -> None:
        mcserver_guilds.append(guild_id)
        added.append(guild_id)

    yield _add
    for guild_id in added:
        mcserver_guilds.remove(guild_id)


@pytest.fixture
def privileges(monkeypatch):
    """權限等級的替身：`levels` 填 `{user_id: PrivilegeLevel}`，`unavailable` 裡的成員身分服務連不上。

    替換 `starDiscord.checks` 的 `resolve_identity` 與 `privilege_of`，`has_privilege`、面板的 check
    與 `is_mcserver_operator` 都經過真的判斷邏輯。"""
    from starDiscord import checks
    from starlib.database import PrivilegeLevel
    from starlib.identity import IdentityUnavailable

    levels: dict[int, PrivilegeLevel] = {}
    unavailable: set[int] = set()

    async def fake_resolve(discord_id, *args, **kwargs):
        if discord_id in unavailable:
            raise IdentityUnavailable
        return levels.get(discord_id)

    monkeypatch.setattr(checks, "resolve_identity", fake_resolve)
    monkeypatch.setattr(checks, "privilege_of", lambda identity: PrivilegeLevel.User if identity is None else identity)
    from types import SimpleNamespace

    return SimpleNamespace(levels=levels, unavailable=unavailable)
