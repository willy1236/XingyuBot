"""社群通知工具的 `prepare`：驗收測試只涵蓋缺 Twitch 與全缺，這裡補不改動原定義與各平台對應的憑證。"""

import asyncio

import pytest
from pydantic_ai.tools import ToolDefinition

from starDiscord.ai_chat.tools import community
from starlib.database import APIType

_ALL = {"twitch", "youtube", "twitter"}
_CREDENTIALS = {"twitch": APIType.Twitch, "youtube": APIType.Google, "twitter": APIType.Rettiwt}


def _prepare(monkeypatch, configured: set[APIType]) -> tuple[ToolDefinition, ToolDefinition | None]:
    monkeypatch.setattr(community.runtime, "is_configured", lambda api_type, seq=1: api_type in configured)
    original = ToolDefinition(
        name="propose_community_notify",
        parameters_json_schema={
            "type": "object",
            "properties": {"platform": {"enum": ["twitch", "youtube", "twitter"], "type": "string"}, "account": {}},
        },
    )
    return original, asyncio.run(community._only_configured_platforms(None, original))


@pytest.mark.parametrize("platform", sorted(_ALL))
def test_each_platform_depends_on_its_own_credential(monkeypatch, platform):
    _, prepared = _prepare(monkeypatch, {_CREDENTIALS[platform]})

    assert prepared.parameters_json_schema["properties"]["platform"]["enum"] == [platform]


def test_prepare_keeps_other_parameters_and_does_not_mutate_the_shared_definition(monkeypatch):
    original, prepared = _prepare(monkeypatch, {APIType.Google})

    assert prepared.parameters_json_schema["properties"]["account"] == {}
    assert original.parameters_json_schema["properties"]["platform"]["enum"] == ["twitch", "youtube", "twitter"]
