"""A-04 的處理函式整合驗收。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands
from sqlalchemy import delete, insert

from e2e.fakes import FRIEND, GUILD_ID, OTHER_CHANNEL_MOD_LOG, OTHER_GUILD_ID, OTHER_VOICE_JAIL, ROLE_JAIL
from e2e.guild_features import set_features
from starDiscord.cmds.command import command
from starlib.database import RoleSaveMember, sqldb

CALLER = 9100000000006101
FIRST = 9100000000006102
SECOND = 9100000000006103
OUTSIDE = 9100000000006104
USERS = {
    uid: SimpleNamespace(id=uid, name=name)
    for uid, name in ((CALLER, "A04 Caller"), (FIRST, "A04 First"), (SECOND, "A04 Second"), (OUTSIDE, "A04 Outside"))
}


def test_stale_jail_interaction_in_unconfigured_guild_has_no_side_effects():
    set_features(
        sqldb,
        OTHER_GUILD_ID,
        jail_config={
            "role_id": ROLE_JAIL,
            "log_channel_id": OTHER_CHANNEL_MOD_LOG,
            "jail_channel_id": OTHER_VOICE_JAIL,
        },
    )
    try:

        def forbidden(action):
            return AsyncMock(side_effect=AssertionError(f"無設定的伺服器不應{action}"))

        channel = SimpleNamespace(send=forbidden("發送頻道訊息"))
        member = SimpleNamespace(
            id=FRIEND,
            voice=SimpleNamespace(channel=channel),
            add_roles=forbidden("加身分組"),
            remove_roles=forbidden("移除身分組"),
            move_to=forbidden("移動成員"),
            edit=forbidden("修改成員"),
        )
        bot = SimpleNamespace(get_channel=lambda _: channel)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=GUILD_ID),
            channel=channel,
            author=USERS[CALLER],
            respond=forbidden("回覆互動"),
            defer=forbidden("確認互動"),
        )
        asyncio.run(command.user_command2.callback(command(bot), ctx, member))
    finally:
        set_features(sqldb, OTHER_GUILD_ID, jail_config=[])


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ((FIRST, SECOND), {"A04 First": 2, "A04 Second": 3}),
        ((), {"A04 Caller": 1}),
    ],
    ids=["guild-list", "fallback-to-caller"],
)
def test_role_count_default_uses_only_this_guilds_list_or_the_caller(monkeypatch, listed, expected):
    async def resolve_member(_converter, _ctx, argument):
        member = USERS.get(int(argument))
        if member is None:
            raise commands.MemberNotFound(argument)
        return member

    monkeypatch.setattr(commands.MemberConverter, "convert", resolve_member)
    rows = [
        {"discord_id": uid, "role_id": 9100000000006200 + index}
        for count, uid in enumerate(USERS, start=1)
        for index in range(count)
    ]
    with sqldb.engine.begin() as conn:
        conn.execute(insert(RoleSaveMember), rows)
    try:
        set_features(sqldb, GUILD_ID, role_count_default_user=[{"user_id": uid} for uid in listed])
        set_features(sqldb, OTHER_GUILD_ID, role_count_default_user=[{"user_id": OUTSIDE}])
        bot = SimpleNamespace()
        ctx = SimpleNamespace(
            bot=bot, guild=SimpleNamespace(id=GUILD_ID), author=USERS[CALLER], defer=AsyncMock(), respond=AsyncMock()
        )

        asyncio.run(command.count.callback(command(bot), ctx, "default"))

        ctx.respond.assert_awaited_once()
        embed = ctx.respond.await_args.kwargs["embed"]
        assert {field.name: int(field.value) for field in embed.fields} == expected
    finally:
        set_features(sqldb, GUILD_ID, role_count_default_user=[])
        set_features(sqldb, OTHER_GUILD_ID, role_count_default_user=[])
        with sqldb.engine.begin() as conn:
            conn.execute(delete(RoleSaveMember).where(RoleSaveMember.discord_id.in_(USERS)))
