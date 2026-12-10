"""A-02：AI 管線各接縫模組的約定——模型設定、角色設定、伺服器開關、定時通知頻道、啟動、tool schema、死碼移除。"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import pkgutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from starlib.database import NotifyChannelType
from tests.ai_chat.fakes import next_guild_id, next_id, patch_seam

ROOT = Path(__file__).resolve().parents[2]


# ── 模型 ──────────────────────────────────────────────────


class TestModel:
    def test_chat_model_is_google_model_and_cached(self):
        from pydantic_ai.models.google import GoogleModel

        from starlib.ai_chat.model import chat_model

        first = chat_model()
        assert isinstance(first, GoogleModel)
        assert chat_model() is first

    def test_safety_settings_block_medium_and_above(self):
        from starlib.ai_chat.model import model_settings

        settings = model_settings()
        safety = settings.get("google_safety_settings")
        assert safety, f"model_settings() 沒有 google_safety_settings：{settings}"
        for entry in safety:
            threshold = entry["threshold"] if isinstance(entry, dict) else entry.threshold
            assert str(getattr(threshold, "value", threshold)).endswith("BLOCK_MEDIUM_AND_ABOVE"), entry


class TestPersona:
    """persona.md 不進 repo，只存在本機與正式機；測試用 tmp_path 的假檔，不依賴 repo 裡有它。"""

    @pytest.fixture(autouse=True)
    def fresh_cache(self):
        from starlib.ai_chat import persona

        persona._persona.cache_clear()
        yield
        persona._persona.cache_clear()

    def test_system_prompt_is_persona_md(self, tmp_path, monkeypatch):
        from starlib.ai_chat import persona

        text = "# 星羽\n\n測試用的角色設定。\n第二段。\n"
        path = tmp_path / "persona.md"
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(persona, "PERSONA_PATH", path)

        assert persona.system_prompt(next_guild_id()) == text

    def test_missing_persona_md_raises_with_copy_hint(self, tmp_path, monkeypatch):
        from starlib.ai_chat import persona

        monkeypatch.setattr(persona, "PERSONA_PATH", tmp_path / "persona.md")

        with pytest.raises(FileNotFoundError) as exc_info:
            persona.system_prompt(next_guild_id())
        assert "persona.example.md" in str(exc_info.value)

    def test_persona_md_ignored_and_example_committed(self):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "starlib/ai_chat/persona.md"], cwd=ROOT, capture_output=True
        )
        assert ignored.returncode == 0, "starlib/ai_chat/persona.md 要被 .gitignore 排除"

        example = ROOT / "starlib" / "ai_chat" / "persona.example.md"
        assert example.is_file(), "repo 要附 persona.example.md 範本"
        assert example.read_text(encoding="utf-8").strip(), "persona.example.md 不能是空的"


# ── 伺服器開關 ────────────────────────────────────────────


class TestAccess:
    def test_unknown_guild_not_enabled(self):
        from starlib.ai_chat import access

        assert access.guild_enabled(next_guild_id()) is False

    def test_set_guild_enabled_takes_effect_and_survives_reload(self, enable_ai):
        from starlib.ai_chat import access

        gid = next_guild_id()
        enable_ai(gid)
        assert access.guild_enabled(gid) is True

        access.load()
        assert access.guild_enabled(gid) is True, "load() 從 DB 讀回開放的伺服器"

        access.set_guild_enabled(gid, False)
        assert access.guild_enabled(gid) is False
        access.load()
        assert access.guild_enabled(gid) is False

    def test_channel_and_user_defaults(self):
        from starlib.ai_chat import access

        assert access.channel_enabled(next_id()) is True
        assert access.user_blocked(next_id()) is False


# ── 定時通知頻道 ──────────────────────────────────────────


class TestScheduledChannel:
    def test_weather_and_apex_channels_are_scheduled(self, notify_channel_rows):
        from starlib.ai_chat.scheduled import is_scheduled_channel

        gid = next_guild_id()
        weather, apex, announce, plain = next_id(), next_id(), next_id(), next_id()
        notify_channel_rows(gid, NotifyChannelType.WeatherForecast, weather)
        notify_channel_rows(gid, NotifyChannelType.ApexRotation, apex)
        notify_channel_rows(gid, NotifyChannelType.AllAnnouncements, announce)

        assert is_scheduled_channel(gid, weather) is True
        assert is_scheduled_channel(gid, apex) is True
        assert is_scheduled_channel(gid, announce) is False
        assert is_scheduled_channel(gid, plain) is False

    def test_other_guild_not_affected(self, notify_channel_rows):
        from starlib.ai_chat.scheduled import is_scheduled_channel

        gid, other = next_guild_id(), next_guild_id()
        weather = next_id()
        notify_channel_rows(gid, NotifyChannelType.WeatherForecast, weather)

        assert is_scheduled_channel(other, weather) is False


# ── 接縫的型別 ────────────────────────────────────────────


class TestSeamTypes:
    def test_exchange_is_frozen_with_card_fields(self):
        from starlib.ai_chat.log import Exchange

        assert dataclasses.is_dataclass(Exchange)
        assert Exchange.__dataclass_params__.frozen  # pyright: ignore[reportAttributeAccessIssue]
        names = {f.name for f in dataclasses.fields(Exchange)}
        assert names >= {
            "guild_id",
            "channel_id",
            "kind",
            "trigger_message_id",
            "trigger_author_id",
            "trigger_content",
            "trigger_at",
            "reply_message_id",
            "reply_content",
            "outcome",
        }

    def test_blocked_event_fields(self):
        from starDiscord.ai_chat.safety import BlockedEvent

        names = {f.name for f in dataclasses.fields(BlockedEvent)}
        assert names >= {"guild_id", "channel_id", "user_id", "kind", "trigger_message_id", "context", "detail"}


# ── 啟動 ──────────────────────────────────────────────────


class TestLifecycle:
    def test_on_ready_loads_access_quota_proactive_in_order_off_loop(self, monkeypatch):
        from starDiscord.ai_chat import lifecycle
        from starlib.ai_chat import access, proactive_channels, quota

        calls: list[tuple[str, bool]] = []
        main = threading.get_ident()

        def recorder(name):
            return lambda: calls.append((name, threading.get_ident() != main))

        monkeypatch.setattr(access, "load", recorder("access"))
        monkeypatch.setattr(quota, "load", recorder("quota"))
        monkeypatch.setattr(proactive_channels, "load", recorder("proactive_channels"))

        asyncio.run(lifecycle.on_ready())

        assert [name for name, _ in calls] == ["access", "quota", "proactive_channels"]
        assert all(off_loop for _, off_loop in calls), "load() 讀 DB，要在 thread 執行"

    @pytest.mark.parametrize("debug_mode", [False, True])
    def test_cog_on_ready_calls_lifecycle_regardless_of_debug_mode(self, bot, monkeypatch, debug_mode):
        from starDiscord.ai_chat import lifecycle
        from starDiscord.cmds.ai_chat import AIChat

        spy = AsyncMock()
        patch_seam(monkeypatch, lifecycle, "on_ready", spy)
        bot.debug_mode = debug_mode

        asyncio.run(AIChat(bot).on_ready())

        spy.assert_awaited_once()


# ── Discord ID 在 tool 參數與結構化輸出一律是字串 ──────────


def _id_fields_not_string(schema: dict, defs: dict | None = None, path: str = "") -> list[str]:
    defs = defs if defs is not None else schema.get("$defs", {})
    bad: list[str] = []

    def resolve(node):
        while isinstance(node, dict) and "$ref" in node:
            node = defs[node["$ref"].rsplit("/", 1)[-1]]
        return node

    def is_string(node) -> bool:
        node = resolve(node)
        if node.get("type") == "string":
            return True
        variants = node.get("anyOf") or node.get("oneOf")
        if variants:
            kinds = [resolve(v) for v in variants]
            return all(k.get("type") in ("string", "null") for k in kinds) and any(
                k.get("type") == "string" for k in kinds
            )
        return False

    def is_string_array(node) -> bool:
        node = resolve(node)
        if node.get("type") == "array":
            return is_string(node.get("items", {}))
        variants = node.get("anyOf") or node.get("oneOf")
        if variants:
            kinds = [resolve(v) for v in variants]
            non_null = [k for k in kinds if k.get("type") != "null"]
            return bool(non_null) and all(is_string_array(k) for k in non_null)
        return False

    def walk(node, where):
        node = resolve(node)
        if not isinstance(node, dict):
            return
        for name, prop in (node.get("properties") or {}).items():
            here = f"{where}.{name}"
            if name.endswith("_ids") and not is_string_array(prop):
                bad.append(here)
            elif name.endswith("_id") and not is_string(prop):
                bad.append(here)
            walk(prop, here)
        for key in ("items", "additionalProperties"):
            if isinstance(node.get(key), dict):
                walk(node[key], f"{where}[]")
        for key in ("anyOf", "oneOf", "allOf"):
            for i, sub in enumerate(node.get(key) or []):
                walk(sub, f"{where}<{i}>")

    walk(schema, path)
    return bad


def _iter_submodules(package_name: str):
    package = importlib.import_module(package_name)
    yield package
    for info in pkgutil.walk_packages(package.__path__, package_name + "."):
        yield importlib.import_module(info.name)


class TestIdFieldsAreStrings:
    def test_checker_catches_integer_ids(self):
        schema = {
            "type": "object",
            "properties": {
                "channel_id": {"type": "integer"},
                "role_ids": {"type": "array", "items": {"type": "integer"}},
            },
        }
        assert _id_fields_not_string(schema) == [".channel_id", ".role_ids"]
        ok = {
            "type": "object",
            "properties": {
                "channel_id": {"type": "string"},
                "member_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "role_ids": {"type": "array", "items": {"type": "string"}},
            },
        }
        assert _id_fields_not_string(ok) == []

    def test_all_tool_parameters(self):
        from pydantic_ai import Tool

        bad = []
        for module in _iter_submodules("starDiscord.ai_chat.tools"):
            for tool in getattr(module, "TOOLS", []):
                assert isinstance(tool, Tool), f"{module.__name__}.TOOLS 只放 Tool：{tool!r}"
                schema = tool.tool_def.parameters_json_schema
                bad += [f"{module.__name__}:{tool.name}{p}" for p in _id_fields_not_string(schema)]
        assert bad == [], f"這些 *_id／*_ids 參數不是字串：{bad}"

    def test_all_agent_output_types(self):
        from pydantic_ai import Agent

        agents = []
        for package in ("starDiscord.ai_chat", "starlib.ai_chat"):
            for module in _iter_submodules(package):
                agents += [(f"{module.__name__}.{n}", v) for n, v in vars(module).items() if isinstance(v, Agent)]
        assert any(name.endswith(".reply_agent") for name, _ in agents), "找不到 reply_agent"

        bad = []
        for name, agent in agents:
            bad += [f"{name}{p}" for p in _id_fields_not_string(agent.output_json_schema())]
        assert bad == [], f"這些 output_type 的 *_id／*_ids 欄位不是字串：{bad}"


# ── 舊 AI 死碼移除 ────────────────────────────────────────


class TestDeadCodeRemoved:
    @pytest.mark.parametrize(
        ("path", "needle"),
        [
            ("starDiscord/cmds/bot_event.py", "ai_access_guilds"),
            ("starDiscord/cmds/bot_event.py", "ai_trigger"),
            ("starDiscord/cmds/owner.py", "resetaichat"),
            ("README.md", "starAI.py"),
            ("README.md", "starAgent.py"),
        ],
    )
    def test_old_ai_code_gone(self, path, needle):
        assert needle not in (ROOT / path).read_text(encoding="utf-8")
