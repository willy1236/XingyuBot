"""投票卡片的 embed 顯示與選項按鈕（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord

from starDiscord.uiElement.view import (
    PollOptionButton,
    PollView,
)
from starlib.database import PollRole
from tests.polls.core_helpers import (
    GUILD_ID,
    FakeBot,
    add_poll,
    fake_chart,  # noqa: F401  (fixture)
)


def test_embed_author_without_custom_avatar(repo):
    """發起人沒有自訂頭像（avatar 為 None）時，embed 改用預設頭像，不會 AttributeError"""
    poll = add_poll(repo)
    member = SimpleNamespace(name="發起人", avatar=None, display_avatar=SimpleNamespace(url="https://cdn/default.png"))
    guild = SimpleNamespace(get_member=lambda uid: member, get_role=lambda rid: None)

    async def go():
        return PollView(poll, repo, FakeBot(None)).embed(guild)  # type: ignore[arg-type]

    embed = asyncio.run(go())
    assert embed.author.name == "發起人"
    assert embed.author.icon_url == "https://cdn/default.png"


def test_everyone_role_counts_as_held_by_all(repo):
    """given @everyone 是限定身分組且設 2 倍，when 沒有其他身分組的成員投票，then 存成 2 倍"""
    poll = add_poll(repo, votes=False)
    repo.merge(PollRole(poll_id=poll.poll_id, role_id=GUILD_ID, is_only_role=True, role_magnification=2))
    # Discord 給的成員身分組清單不含 @everyone
    data = {"user": {"id": "7002", "username": "voter", "discriminator": "0", "avatar": None}, "roles": []}
    state = discord.Client(intents=discord.Intents.none())._connection
    member = discord.Member(data=data, guild=discord.Object(GUILD_ID), state=state)  # type: ignore[arg-type]

    async def send_message(content, **kwargs):
        pass

    async def go():
        view = PollView(poll, repo, FakeBot(None))
        button = next(item for item in view.children if isinstance(item, PollOptionButton))
        interaction = SimpleNamespace(user=member, response=SimpleNamespace(send_message=send_message), message=None)
        await button.callback(interaction)  # type: ignore[arg-type]

    asyncio.run(go())
    assert [(vote.discord_id, vote.vote_magnification) for vote, _ in repo.get_user_poll(poll.poll_id, 7002)] == [
        (7002, 2)
    ]
