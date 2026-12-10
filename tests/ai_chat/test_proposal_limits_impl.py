"""提案的項目與 embed 長度上限、很快按下確認時的紀錄。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib import sqldb as real_sqldb
from tests.ai_chat.fakes import make_interaction, make_message, next_id
from tests.ai_chat.test_memory import memories
from tests.ai_chat.test_proposal import ADDED, fake_change, make_ctx, proposal_rows, run, scene  # noqa: F401

#: Discord embed description 的上限
EMBED_LIMIT = 4096


def in_thread(fn, *args):
    try:
        return fn(*args)
    finally:
        real_sqldb.release_session()


def contents_of(user_id: int) -> list[str]:
    return [content for content, _ in memories(user_id)]


@pytest.fixture
def user(real_memory) -> int:
    user_id = next_id()
    real_memory.append(user_id)
    return user_id


# ── 提案 embed 長度 ───────────────────────────────────────


def long_items(count: int) -> list:
    return [
        fake_change(
            key=f"k{i}",
            label=f"頻道通知項目{i:02d}",
            before="舊" * 360,
            after="新" * 360,
            notes=("bot 缺少權限" * 10,),
        )
        for i in range(count)
    ]


class TestProposalFitsEmbed:
    @pytest.mark.parametrize("count", [6, 12, 20])
    def test_long_proposal_keeps_every_item_within_limit(self, count):
        from starDiscord.ai_chat.proposal import proposal_embed

        description = proposal_embed(long_items(count)).description

        assert len(description) <= EMBED_LIMIT
        for i in range(count):
            [line] = [line for line in description.splitlines() if f"頻道通知項目{i:02d}" in line]
            assert "舊" in line and "→ 新" in line, "舊值與新值都要看得到"

    def test_result_embed_with_long_failures_stays_within_limit(self):
        from starDiscord.ai_chat.proposal import _result_embed

        items = long_items(12)
        results = [(False, "設定已被變更，目前：" + "值" * 600)] * len(items)

        description = _result_embed(items, results).description

        assert len(description) <= EMBED_LIMIT
        assert description.count("❌ ") == len(items)

    def test_short_proposal_is_not_truncated(self):
        from starDiscord.ai_chat.proposal import proposal_embed

        assert "…" not in proposal_embed([fake_change()]).description

    def test_too_many_items_are_refused(self, scene):  # noqa: F811
        from starDiscord.ai_chat.proposal import MAX_ITEMS, propose

        ctx = make_ctx(scene)
        for i in range(MAX_ITEMS):
            assert run(propose(ctx, fake_change(key=f"k{i}"))) == ADDED

        refused = run(propose(ctx, fake_change(key="one-more")))

        assert "分次" in refused
        assert len(ctx.deps.proposal) == MAX_ITEMS
        assert run(propose(ctx, fake_change(key="k0", after="改過"))) != refused, "取代既有項目不算新增"


# ── 很快按下確認 ──────────────────────────────────────────


def test_confirm_before_pending_row_is_written_still_records_applied(scene, enable_ai, monkeypatch):  # noqa: F811
    from starDiscord.ai_chat import pipeline
    from starlib.ai_chat import proposals

    enable_ai(scene.guild.id)
    item = fake_change()

    async def fake_run(prompt, *, deps, **kwargs):
        deps.proposal.append(item)
        return SimpleNamespace(output="請確認", usage=SimpleNamespace(total_tokens=1, requests=1))

    monkeypatch.setattr(pipeline.reply_agent, "run", fake_run)
    monkeypatch.setattr(pipeline, "chat_model", lambda: None)
    original = proposals.record_pending

    def slow_record_pending(*args):
        time.sleep(0.5)
        original(*args)

    monkeypatch.setattr(proposals, "record_pending", slow_record_pending)

    sent = MagicMock(spec=discord.Message)
    sent.id = next_id()
    sent.edit = AsyncMock()
    msg = make_message(scene.channel, scene.speaker, f"{scene.bot.user.mention}", mentions=[scene.bot.user])
    msg.reply = AsyncMock(return_value=sent)

    async def go():
        handling = asyncio.create_task(pipeline.handle_message(scene.bot, msg))
        while not msg.reply.await_count:
            await asyncio.sleep(0.01)
        view = msg.reply.await_args.kwargs["view"]
        view.message = sent
        [button] = [c for c in view.children if c.label == "確認"]
        await button.callback(make_interaction(scene.speaker, sent))
        await handling
        real_sqldb.release_session()

    run(go())

    assert [row["status"] for row in proposal_rows(sent)] == ["applied"]
