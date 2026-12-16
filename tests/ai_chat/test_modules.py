"""A-02：AI 管線各接縫模組的約定——模型設定、角色設定、伺服器開關、定時通知頻道、啟動、tool schema、死碼移除。"""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.ai_chat.fakes import patch_seam

ROOT = Path(__file__).resolve().parents[2]


# ── 模型 ──────────────────────────────────────────────────


# ── 伺服器開關 ────────────────────────────────────────────


# ── 定時通知頻道 ──────────────────────────────────────────


# ── 接縫的型別 ────────────────────────────────────────────


# ── 啟動 ──────────────────────────────────────────────────


class TestLifecycle:
    @pytest.mark.parametrize("debug_mode", [False])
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
