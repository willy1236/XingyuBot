"""A-07 實作細節：`propose_persona` 遇到沒有變化的提案時不加入。"""

from __future__ import annotations

import asyncio

import pytest

from tests.ai_chat.test_persona_proposal import call_tool, make_ctx, scene, set_current  # noqa: F401  fixture

pytestmark = pytest.mark.usefixtures("real_persona")


class TestNoChange:
    def test_same_text_is_not_proposed(self, scene):
        set_current(scene.guild.id, "一樣的內容")
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, "  一樣的內容 "))

        assert "相同" in reply
        assert ctx.deps.proposal == []

    def test_clear_without_supplement_is_not_proposed(self, scene):
        ctx = make_ctx(scene)

        reply = asyncio.run(call_tool(ctx, None))

        assert "沒有補充說明" in reply
        assert ctx.deps.proposal == []
