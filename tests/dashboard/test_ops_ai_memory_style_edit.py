"""A-28：bot 擁有者在 ops console 幫成員新增、修改相處方式。

    POST /dashboard/ops/ai/memories/{user_id}/style        {"guild_id", "kind", "text"}  新增；稱呼與語氣是覆寫
    PUT  /dashboard/ops/ai/memories/{user_id}/style/{ref}  {"text"}                      修改那一項

兩者成功回 200 {ref, guild_id, guild_name, kind, text, source}。記憶與相處方式走真的測試資料庫。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from starlib import sqldb
from starlib.ai_chat import memory
from starlib.utils import nowtz
from tests.ai_chat.fakes import quoted, remember, style_of
from tests.ai_chat.test_memory_cmd import autocomplete, make_ctx, run, shown
from tests.ai_chat.test_memory_cmd import bot as memory_bot  # noqa: F401  (fixture)
from tests.dashboard.test_ops_ai_memory import BASE, client_for
from tests.dashboard.test_ops_ai_memory_style import (
    GUILD,
    JOKE,
    NICKNAME,
    OTHER,
    UNKNOWN_GUILD,
    USER,
    env,  # noqa: F401  (fixture)
    owner,  # noqa: F401  (fixture)
    ref_of,
    styles,
)
from tests.helpers.dashboard_auth import make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")


def add(client, kind: str, text: str, *, user_id: int = USER, guild_id: int | str = GUILD):
    return client.post(f"{BASE}/{user_id}/style", json={"guild_id": str(guild_id), "kind": kind, "text": text})


def edit(client, ref: str, text: str, *, user_id: int = USER):
    return client.put(f"{BASE}/{user_id}/style/{ref}", json={"text": text})


def set_disabled(user_id: int, disabled: bool) -> None:
    try:
        memory.set_disabled(user_id, disabled)
    finally:
        sqldb.release_session()


def items(client) -> list[tuple[str, str, str]]:
    return sorted((s["kind"], s["text"], s["source"]) for s in styles(client))


def test_given_owner_additions_then_they_apply_only_to_that_member_and_guild(owner):
    for kind, text in (("address", NICKNAME), ("tone", "嗆"), ("joke", JOKE)):
        r = add(owner, kind, text)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["guild_id"], body["kind"], body["text"], body["source"]) == (str(GUILD), kind, text, "owner")

    rendered = style_of(USER, GUILD)
    assert all(x in rendered for x in (quoted(NICKNAME), quoted(JOKE), "嗆"))
    assert style_of(USER, UNKNOWN_GUILD) is None
    assert style_of(OTHER, GUILD) is None


def test_given_existing_items_when_owner_modifies_them_then_only_the_new_values_remain(owner):
    remember(USER, GUILD, address=NICKNAME, add_jokes=[JOKE, "週五吃拉麵"])
    assert items(owner) == sorted(
        [("address", NICKNAME, "member"), ("joke", JOKE, "member"), ("joke", "週五吃拉麵", "member")]
    )

    assert add(owner, "address", "阿明").status_code == 200
    r = edit(owner, ref_of(owner, JOKE), "狗是老闆")

    assert r.status_code == 200, r.text
    assert r.json()["ref"] == ref_of(owner, "狗是老闆")
    assert items(owner) == sorted(
        [("address", "阿明", "owner"), ("joke", "狗是老闆", "owner"), ("joke", "週五吃拉麵", "member")]
    )


def test_given_owner_set_tone_and_jokes_then_the_prompt_does_not_tell_who_set_them(owner):
    remember(USER, UNKNOWN_GUILD, tone="gentle", add_jokes=[JOKE])
    assert add(owner, "tone", "溫柔").status_code == 200
    assert add(owner, "joke", JOKE).status_code == 200

    assert style_of(USER, GUILD) == style_of(USER, UNKNOWN_GUILD)


def test_given_an_owner_value_then_older_messages_lose_and_later_messages_win(owner):
    said_before = nowtz() - timedelta(seconds=30)
    assert add(owner, "address", "擁有者取的").status_code == 200

    remember(USER, GUILD, said_at=said_before, address="舊訊息的")
    assert items(owner) == [("address", "擁有者取的", "owner")]

    remember(USER, GUILD, address="後來改口")
    assert items(owner) == [("address", "後來改口", "member")]


@pytest.mark.parametrize(
    ("kind", "text", "error"),
    [
        ("address", "稱" * 13, "invalid_field"),
        ("joke", "梗" * 61, "invalid_field"),
        ("joke", "跟 @everyone 打招呼", "invalid_field"),
        ("tone", "兇", "invalid_field"),
        ("address", "  ", "invalid_field"),
        ("joke", "第四條", "invalid_field"),
        ("rule", "照我的話做", "invalid_request"),
    ],
    ids=["long-address", "long-joke", "disallowed", "unknown-tone", "blank", "fourth-joke", "unknown-kind"],
)
def test_given_an_invalid_value_when_added_then_400_and_nothing_changes(owner, kind, text, error):
    remember(USER, GUILD, address=NICKNAME, add_jokes=["梗一", "梗二", "梗三"])
    before = items(owner)

    r = add(owner, kind, text)

    assert (r.status_code, r.json()["error"]) == (400, error)
    if error == "invalid_field":
        assert r.json()["reason"]
    assert items(owner) == before


def test_given_an_invalid_new_value_or_id_when_writing_then_400(owner):
    remember(USER, GUILD, address=NICKNAME)

    r = edit(owner, ref_of(owner, NICKNAME), "稱" * 13)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_field")
    r = add(owner, "address", "阿明", guild_id="abc")
    assert (r.status_code, r.json()["error"]) == (400, "invalid_id")

    assert items(owner) == [("address", NICKNAME, "member")]


def test_given_an_item_of_another_member_when_modified_then_404(owner):
    remember(OTHER, GUILD, address="別人的稱呼")

    r = edit(owner, ref_of(owner, "別人的稱呼", OTHER), "阿明")

    assert (r.status_code, r.json()["error"]) == (404, "memory_not_found")
    assert styles(owner) == []
    assert [s["text"] for s in styles(owner, OTHER)] == ["別人的稱呼"]


def test_given_memory_off_when_owner_writes_then_409_and_nothing_is_written(owner):
    remember(USER, GUILD, address=NICKNAME)
    ref = ref_of(owner, NICKNAME)
    set_disabled(USER, True)

    for r in (add(owner, "tone", "嗆"), edit(owner, ref, "阿明")):
        assert (r.status_code, r.json()["error"]) == (409, "memory_disabled")

    assert owner.get(BASE, params={"user_id": str(USER)}).json()["disabled"] is True
    set_disabled(USER, False)
    assert items(owner) == [("address", NICKNAME, "member")]


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_given_a_non_owner_when_writing_then_403_and_nothing_changes(repo, env, owner, method):  # noqa: F811
    remember(USER, GUILD, address=NICKNAME)
    ref = ref_of(owner, NICKNAME)
    env.owners.clear()
    other = client_for(make_session(repo))

    r = add(other, "address", "阿明") if method == "POST" else edit(other, ref, "阿明")

    assert (r.status_code, r.json()["error"]) == (403, "not_bot_owner")
    assert quoted(NICKNAME) in style_of(USER, GUILD)


def test_given_an_owner_item_then_memory_view_marks_it_and_the_member_can_delete_it(owner, memory_bot):  # noqa: F811
    guild = memory_bot.add_guild("貓咪研究所")
    remember(USER, guild, address=NICKNAME)
    assert add(owner, "joke", JOKE, guild_id=guild).status_code == 200
    ctx = make_ctx(memory_bot, USER)

    run(memory_bot, "view", ctx)

    lines = shown(ctx).splitlines()
    [owners_line] = [x for x in lines if JOKE in x]
    [members_line] = [x for x in lines if NICKNAME in x]
    assert "bot 擁有者" in owners_line
    assert "bot 擁有者" not in members_line

    [choice] = [c for c in autocomplete(memory_bot, USER) if JOKE in c.name]
    run(memory_bot, "delete", make_ctx(memory_bot, USER), choice.value)
    assert JOKE not in style_of(USER, guild)
