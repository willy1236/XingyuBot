"""投票卡片的 embed 顯示（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from starDiscord.uiElement.view import (
    PollView,
)
from tests.polls.core_helpers import (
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
