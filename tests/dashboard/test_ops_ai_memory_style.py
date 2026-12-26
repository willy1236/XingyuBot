"""A-26：ops console 查看、刪除成員的相處方式（`starServer/dashboard/ops_ai_memory.py`）。

    GET    /dashboard/ops/ai/memories?user_id=                  回應另有 styles: [{ref, guild_id, guild_name, kind, text}]
    DELETE /dashboard/ops/ai/memories/{user_id}/style/{ref}     204；查無、不屬於該成員或格式不符 404 memory_not_found
    DELETE /dashboard/ops/ai/memories/{user_id}                 連相處方式一起刪

記憶與相處方式走真的測試資料庫（寫入經 `memory.extract`，跨連線看不到 `repo` 的外層交易），測完刪掉用到的成員。
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from starlib import sclient, sqldb
from starServer.dashboard import db
from tests.ai_chat.fakes import delete_rows_if_table, quoted, remember, style_of
from tests.dashboard.test_ops_ai_memory import BASE, client_for
from tests.helpers.dashboard_auth import USER_ID, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

GUILD = 9190000000000041
UNKNOWN_GUILD = 9190000000000042
USER = 9190000000000043
OTHER = 9190000000000045
NICKNAME = "阿哲大王"
JOKE = "貓是老闆"


@pytest.fixture
def env(monkeypatch):
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    state = SimpleNamespace(owners={int(USER_ID)})
    guild = SimpleNamespace(id=GUILD, name="測試伺服器", unavailable=False)

    class FakeBot:
        guilds = [guild]

        async def is_owner(self, user):
            return user.id in state.owners

        def is_ready(self):
            return True

        def get_guild(self, guild_id):
            return guild if guild_id == GUILD else None

        def submit(self, coro):
            return asyncio.run_coroutine_threadsafe(coro, loop)

    monkeypatch.setattr(sclient, "bot", FakeBot())
    # 記憶走全域 sqldb：後台 executor 每次跑完要釋放的是它，不是 `dashboard_env` 換上的 repo
    monkeypatch.setattr(db, "sqldb", sqldb)
    yield state
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()
    for table in ("ai_chat.ai_memory", "ai_chat.ai_member_style", "ai_chat.ai_memory_pref"):
        delete_rows_if_table(sqldb.engine, table, "user_id = ANY(:ids)", {"ids": [USER, OTHER]})
    sqldb.release_session()


@pytest.fixture
def owner(repo, env):
    return client_for(make_session(repo))


def styles(client, user_id: int = USER) -> list[dict]:
    r = client.get(BASE, params={"user_id": str(user_id)})
    assert r.status_code == 200, r.text
    return r.json()["styles"]


def ref_of(client, text: str, user_id: int = USER) -> str:
    [item] = [s for s in styles(client, user_id) if s["text"] == text]
    return item["ref"]


def test_given_styles_in_two_guilds_when_listed_then_each_item_names_its_guild(owner):
    remember(USER, GUILD, address=NICKNAME, tone="teasing", add_jokes=[JOKE])
    remember(USER, UNKNOWN_GUILD, tone="gentle")
    remember(OTHER, GUILD, address="別人的稱呼")

    listed = styles(owner)

    assert sorted((s["guild_id"], s["guild_name"], s["kind"], s["text"]) for s in listed) == sorted(
        [
            (str(GUILD), "測試伺服器", "address", NICKNAME),
            (str(GUILD), "測試伺服器", "tone", "嗆"),
            (str(GUILD), "測試伺服器", "joke", JOKE),
            (str(UNKNOWN_GUILD), None, "tone", "溫柔"),
        ]
    )
    assert len({s["ref"] for s in listed}) == len(listed)


def test_given_one_item_when_deleted_then_the_rest_stay(owner):
    remember(USER, GUILD, address=NICKNAME, add_jokes=[JOKE, "週五吃拉麵"])

    r = owner.delete(f"{BASE}/{USER}/style/{ref_of(owner, JOKE)}")

    assert (r.status_code, r.content) == (204, b"")
    assert sorted(s["text"] for s in styles(owner)) == sorted([NICKNAME, "週五吃拉麵"])
    assert quoted(JOKE) not in style_of(USER, GUILD)


def test_given_delete_all_then_styles_are_gone_for_that_member_only(owner):
    remember(USER, GUILD, address=NICKNAME)
    remember(OTHER, GUILD, address="別人的稱呼")

    r = owner.delete(f"{BASE}/{USER}")

    assert r.status_code == 204
    assert styles(owner) == []
    assert style_of(USER, GUILD) is None
    assert style_of(OTHER, GUILD) is not None


@pytest.mark.parametrize("ref", ["theirs", "s:abc:address", f"s:{GUILD}:nope"], ids=["other-member", "bad", "no-item"])
def test_given_an_item_that_is_not_theirs_when_deleted_then_404(owner, ref):
    remember(USER, UNKNOWN_GUILD, tone="serious")
    remember(OTHER, GUILD, address="別人的稱呼")
    if ref == "theirs":
        ref = ref_of(owner, "別人的稱呼", OTHER)

    r = owner.delete(f"{BASE}/{USER}/style/{ref}")

    assert (r.status_code, r.json()["error"]) == (404, "memory_not_found")
    assert style_of(OTHER, GUILD) is not None
    assert style_of(USER, UNKNOWN_GUILD) is not None


def test_given_a_bad_user_id_when_deleting_a_style_then_400(owner):
    r = owner.delete(f"{BASE}/abc/style/s:{GUILD}:address")

    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")


def test_given_a_non_owner_when_deleting_a_style_then_403_and_it_stays(repo, owner, env):
    remember(USER, GUILD, address=NICKNAME)
    ref = ref_of(owner, NICKNAME)
    env.owners.clear()

    r = client_for(make_session(repo)).delete(f"{BASE}/{USER}/style/{ref}")

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
    assert style_of(USER, GUILD) is not None
