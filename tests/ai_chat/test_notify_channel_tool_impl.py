"""`propose_channel_notify` 的實作細節：種類不支援的欄位、長自訂文字在提案上的顯示。"""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from starDiscord.ai_chat.deps import ChatDeps
from starDiscord.ai_chat.tools.notify_channels import TOOLS, propose_channel_notify
from starlib.database import NotifyChannelType as T
from starlib.notify_fields import MESSAGE_MAX_LENGTH, channel_spec
from tests.helpers.dashboard_notifies import OK_CHANNEL, OK_ROLE
from tests.helpers.settings import settings_guild, tool_ctx, tx_db  # noqa: F401  (fixture)


def propose(spec, *, role_id=None, message=None):
    ctx = tool_ctx(settings_guild())
    reply = asyncio.run(propose_channel_notify(ctx, spec.key, str(OK_CHANNEL), role_id, message, False))
    return reply, ctx.deps.proposal


@pytest.mark.parametrize(
    ("notify_type", "kwargs", "label"),
    [
        (T.WeatherForecast, {"role_id": str(OK_ROLE)}, "身分組"),
        (T.AllAnnouncements, {"message": "hi"}, "自訂文字"),
    ],
)
def test_unsupported_field_is_reported(tx_db, notify_type, kwargs, label):
    reply, proposal = propose(channel_spec(notify_type), **kwargs)

    assert "不支援" in reply and label in reply
    assert proposal == []


def test_long_message_is_truncated_in_the_proposal_only(tx_db):
    message = "歡迎\n" + "x" * (MESSAGE_MAX_LENGTH - 3)

    _, [item] = propose(channel_spec(T.MemberJoin), message=message)

    assert len(item.after) < 400 and "\n" not in item.after
    assert item.values["message"] == message


def test_model_may_omit_unused_arguments(tx_db):
    ctx = tool_ctx(settings_guild())
    args = {"notify_type": channel_spec(T.AllAnnouncements).key, "channel_id": str(OK_CHANNEL)}

    def reply(messages, info):
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("propose_channel_notify", args)])
        return ModelResponse(parts=[TextPart("好")])

    Agent(FunctionModel(reply), deps_type=ChatDeps, tools=TOOLS).run_sync("設定公告", deps=ctx.deps)

    assert [item.key for item in ctx.deps.proposal] == [args["notify_type"]]
