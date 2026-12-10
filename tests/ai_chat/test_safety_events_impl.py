"""A-10 的實作決定（驗收測試 `test_safety_events.py`、`test_ops_ai_events.py` 沒涵蓋的部分）：
從 `str(exc)` 解析擋下原因、`report_blocked` 的失敗隔離、通知帶的對話內容長度。"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic_ai import Agent
from pydantic_ai.capabilities import RaiseContentFilterError
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.function import FunctionModel

from starlib.ai_chat.model import failure_reason
from tests.ai_chat.fakes import embed_text, make_bot, next_guild_id, next_id


def _filtered(details: dict) -> ContentFilterError:
    def fn(messages, info):
        return ModelResponse(parts=[], finish_reason="content_filter", provider_details=details)

    agent = Agent(FunctionModel(fn), retries={"output": 0}, capabilities=[RaiseContentFilterError()])
    with pytest.raises(ContentFilterError) as caught:
        asyncio.run(agent.run("hi"))
    return caught.value


class TestFailureReason:
    """pipeline 存的 detail 是 `str(exc)`：message 加上完整的 ModelResponse JSON，兩種擋法都要解析得出來。"""

    @pytest.mark.parametrize(
        ("details", "expected"),
        [
            ({"finish_reason": "SAFETY", "safety_ratings": [{"category": "HARM_CATEGORY_HARASSMENT"}]}, "SAFETY"),
            ({"finish_reason": "PROHIBITED_CONTENT"}, "PROHIBITED_CONTENT"),
            ({"block_reason": "JAILBREAK", "block_reason_message": "blocked"}, "JAILBREAK"),
        ],
        ids=["response_safety", "prohibited", "prompt_blocked"],
    )
    def test_from_str_of_real_exception(self, details, expected):
        exc = _filtered(details)
        detail = str(exc)

        assert "body:" in detail, "detail 要保留 provider 回應全文"
        assert failure_reason(detail) == expected

    def test_message_only(self):
        assert failure_reason("Content filter triggered. Block reason: 'SAFETY'") == "SAFETY"

    def test_unparseable_is_none(self):
        assert failure_reason("something unexpected") is None
        assert failure_reason("x, body:\nnot json") is None


def make_event(**overrides):
    from starDiscord.ai_chat.safety import BlockedEvent

    values: dict[str, Any] = dict(
        guild_id=next_guild_id(),
        channel_id=next_id(),
        user_id=next_id(),
        kind="reply",
        trigger_message_id=next_id(),
        context="對話",
        detail="Content filter triggered. Finish reason: 'SAFETY'",
    )
    values.update(overrides)
    return BlockedEvent(**values)


def report_channel() -> MagicMock:
    ch = MagicMock(spec=discord.TextChannel)
    ch.send = AsyncMock()
    return ch


class TestReportBlocked:
    def test_record_failure_still_notifies_and_does_not_raise(self, monkeypatch, caplog):
        from starDiscord.ai_chat import safety
        from starlib.ai_chat import safety_events

        def boom(event):
            raise RuntimeError("db down")

        monkeypatch.setattr(safety_events, "record", boom)
        bot = make_bot()
        channel = report_channel()
        bot._report_channel = MagicMock(return_value=channel)

        asyncio.run(safety.report_blocked(bot, make_event()))

        channel.send.assert_awaited_once()
        assert "寫入失敗" in embed_text(channel.send.await_args.kwargs["embed"])
        assert any(r.exc_info and isinstance(r.exc_info[1], RuntimeError) for r in caplog.records)

    def test_send_failure_does_not_raise(self, monkeypatch, caplog):
        from starDiscord.ai_chat import safety
        from starlib.ai_chat import safety_events

        monkeypatch.setattr(safety_events, "record", lambda event: 1)
        bot = make_bot()
        channel = report_channel()
        channel.send.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
        bot._report_channel = MagicMock(return_value=channel)

        asyncio.run(safety.report_blocked(bot, make_event()))

        assert any(r.exc_info and isinstance(r.exc_info[1], discord.HTTPException) for r in caplog.records)


class TestNoticeEmbed:
    def test_context_keeps_only_the_tail(self):
        from starDiscord.ai_chat import safety

        context = "開頭" + "中" * 1000 + "最後一句"
        text = embed_text(safety.notice_embed(make_bot(), make_event(context=context), 7))

        assert "最後一句" in text and "開頭" not in text
        assert "SAFETY" in text and "7" in text

    def test_proactive_shows_proactive_instead_of_member(self):
        from starDiscord.ai_chat import safety

        text = embed_text(safety.notice_embed(make_bot(), make_event(user_id=None, kind="proactive"), 1))

        assert "主動插話" in text

    def test_embed_fields_fit_discord_limits(self):
        from starDiscord.ai_chat import safety

        embed = safety.notice_embed(make_bot(), make_event(context="`" * 3000), 1)

        assert all(len(f.value) <= 1024 for f in embed.fields)
        assert len(embed) <= 6000
