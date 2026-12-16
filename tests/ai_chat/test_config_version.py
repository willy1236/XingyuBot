"""A-20：設定版本（`starlib.ai_chat.config_version`）與版本內容表 `ai_config_version`。

接縫：`agent.config_base()` 回傳與伺服器無關的版本內容，`functools.cache` 只算一次；測試清它模擬重啟。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from google.genai.types import HarmBlockThreshold, HarmCategory
from pydantic_ai.models.google import GoogleModelSettings
from sqlalchemy import text

from starlib import sqldb
from starlib.ai_chat import model, persona
from tests.ai_chat.analytics import (  # noqa: F401  pytest fixtures
    chat,
    persona_file,
    restart,
    run_pipeline,
)
from tests.ai_chat.fakes import patch_seam


def version_row(version: str) -> dict:
    with sqldb.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM ai_chat.ai_config_version WHERE version = :v"), {"v": version}
        ).mappings()
        [row] = [dict(r) for r in rows]
    return row


def set_supplement(guild_id: int, value: str) -> None:
    persona.set_supplement(guild_id, value)
    sqldb.release_session()


def versions(scene) -> tuple[str, str]:
    """（完整版本, 全域版本）。"""
    full = run_pipeline(scene).row["config_version"]
    return full, version_row(full)["base_version"]


# ── digest 與 register ────────────────────────────────────


def register(base: dict, supplement: str | None, serves: bool) -> str:
    from starlib.ai_chat import config_version

    try:
        return config_version.register(base, supplement, serves)
    finally:
        sqldb.release_session()


class BrokenDB:
    """任何寫入都失敗的 `sqldb`。"""

    def __init__(self):
        self.touched = 0

    def release_session(self):
        pass

    def __getattr__(self, name):
        self.touched += 1
        raise RuntimeError("db down")


# ── 管線寫入的版本 ────────────────────────────────────────


def _change_persona_file(monkeypatch, path):
    path.write_text("# 另一個角色\n", encoding="utf-8")


def _change_agent_constant(name):
    def change(monkeypatch, path):
        from starDiscord.ai_chat import agent

        monkeypatch.setattr(agent, name, getattr(agent, name) + "\n- 新規則")

    return change


def _change_persona_constant(name):
    def change(monkeypatch, path):
        patch_seam(monkeypatch, persona, name, getattr(persona, name) + "（改）")

    return change


def _change_safety(monkeypatch, path):
    settings = GoogleModelSettings(
        google_safety_settings=[
            {"category": HarmCategory.HARM_CATEGORY_HARASSMENT, "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH}
        ],
        max_retries=0,
    )
    patch_seam(monkeypatch, model, "model_settings", lambda: settings)


def _change_model_name(monkeypatch, path):
    patch_seam(monkeypatch, model, "MODEL_NAME", "gemini-other")


def _change_timeout(monkeypatch, path):
    patch_seam(monkeypatch, model, "CHAT_TIMEOUT_SECONDS", 45)


def _change_tool_description(monkeypatch, path):
    from starDiscord.ai_chat.agent import reply_agent

    tool = reply_agent._function_toolset.tools["lookup_member_memory"]
    monkeypatch.setattr(tool, "description", "改過的說明")


@pytest.fixture(autouse=True)
def fresh_base():
    """測試改過版本內容後清快取，不讓它漏到別的測試。"""
    yield
    from starDiscord.ai_chat import agent

    clear = getattr(getattr(agent, "config_base", None), "cache_clear", None)
    if clear:
        clear()


def test_version_write_failure_does_not_block_reply(chat, real_persona, monkeypatch):
    from starlib.ai_chat import config_version

    set_supplement(chat.guild.id, f"只有這個測試用 {uuid4()}")
    monkeypatch.setattr(config_version, "sqldb", BrokenDB())

    result = run_pipeline(chat)

    result.message.reply.assert_awaited_once()
    result.message.add_reaction.assert_not_awaited()
    assert result.row["outcome"] == "replied"
    assert len(result.row["config_version"]) == 12
