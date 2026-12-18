"""A-03 在 Discord 事件入口驗證角色優先順序與規則比對。"""

import asyncio
from types import SimpleNamespace

import pytest

from e2e.guild_features import set_features
from starDiscord.cmds import bot_event
from starlib import sqldb
from tests.ai_chat.fakes import make_bot, make_channel, make_guild, make_member, make_message

GUILD = 9100000000003301
MEMBER = 9100000000003302
EXEMPT_ROLE = 9100000000003303
STRICT_ROLE = 9100000000003304
NICKNAME_ROLE = 9100000000003305


@pytest.fixture
def a03_event():
    bot = make_bot()
    guild = make_guild(bot, GUILD)
    member = make_member(guild, user_id=MEMBER)
    set_features(
        sqldb,
        GUILD,
        keyword_guard={
            "pattern": "RegularKey",
            "strict_pattern": "RegularKey|StrictKey",
            "warning_text": "請遵守測試規則",
            "timeout_reason": "觸發測試關鍵字",
        },
        keyword_guard_role=[
            {"role_id": EXEMPT_ROLE, "mode": "exempt"},
            {"role_id": STRICT_ROLE, "mode": "strict"},
        ],
        nickname_role={"pattern": "A03Nick", "role_id": NICKNAME_ROLE},
    )
    try:
        yield bot_event.event(bot), guild, member
    finally:
        set_features(sqldb, GUILD, keyword_guard=[], nickname_role=[])


@pytest.mark.parametrize(
    ("roles", "content", "expected"),
    [
        pytest.param([], "rEGULARkEY", 1, id="ordinary-case-insensitive"),
        pytest.param([STRICT_ROLE], "sTRICTkEY", 1, id="strict-case-insensitive"),
        pytest.param([EXEMPT_ROLE, STRICT_ROLE], "StrictKey", 0, id="exempt-before-strict"),
    ],
)
def test_keyword_role_priority_and_case(a03_event, roles, content, expected):
    listener, guild, member = a03_event
    roles_by_id = {role_id: SimpleNamespace(id=role_id) for role_id in roles}
    member.roles = list(roles_by_id.values())
    member.get_role.side_effect = roles_by_id.get
    message = make_message(make_channel(guild), member, content)

    asyncio.run(listener.on_message(message))

    assert member.timeout_for.await_count == expected
    if not expected:
        message.delete.assert_not_awaited()
        message.channel.send.assert_not_awaited()


@pytest.mark.parametrize(
    ("nickname", "already_has_role"),
    [
        pytest.param("Club A03Nick Guest", False, id="search-inside-nickname"),
        pytest.param("Club a03nick Guest", True, id="case-sensitive-removes-role"),
    ],
)
def test_nickname_search_is_case_sensitive(a03_event, nickname, already_has_role):
    listener, guild, member = a03_event
    role = SimpleNamespace(id=NICKNAME_ROLE)
    guild.get_role.side_effect = {NICKNAME_ROLE: role}.get
    member.roles = [role] if already_has_role else []
    member.get_role.side_effect = {current.id: current for current in member.roles}.get
    member.nick = nickname

    asyncio.run(listener.on_member_update(SimpleNamespace(nick="Previous Nick"), member))

    changed, unchanged = (
        (member.remove_roles, member.add_roles)
        if already_has_role
        else (
            member.add_roles,
            member.remove_roles,
        )
    )
    assert changed.await_count == 1
    assert changed.await_args.args == (role,)
    unchanged.assert_not_awaited()
