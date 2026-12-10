"""A-20：設定版本（`starlib.ai_chat.config_version`）與版本內容表 `ai_config_version`。

接縫：`agent.config_base()` 回傳與伺服器無關的版本內容，`functools.cache` 只算一次；測試清它模擬重啟。
"""

from __future__ import annotations

import json
import re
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

SNAPSHOT_KEYS = {
    "persona",
    "rules",
    "supplement_framing",
    "tools",
    "model",
    "safety",
    "chat_timeout",
    "request_limit",
    "supplement",
    "serves_mcserver",
}


def version_row(version: str) -> dict:
    with sqldb.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM ai_chat.ai_config_version WHERE version = :v"), {"v": version}
        ).mappings()
        [row] = [dict(r) for r in rows]
    return row


@pytest.fixture(autouse=True)
def fresh_base():
    """測試改過版本內容後清快取，不讓它漏到別的測試。"""
    yield
    from starDiscord.ai_chat import agent

    clear = getattr(getattr(agent, "config_base", None), "cache_clear", None)
    if clear:
        clear()


@pytest.fixture
def real_persona_for(request):
    request.getfixturevalue("real_persona")


def set_supplement(guild_id: int, value: str) -> None:
    persona.set_supplement(guild_id, value)
    sqldb.release_session()


def versions(scene) -> tuple[str, str]:
    """（完整版本, 全域版本）。"""
    full = run_pipeline(scene).row["config_version"]
    return full, version_row(full)["base_version"]


# ── digest 與 register ────────────────────────────────────


def test_digest_is_12_hex_and_independent_of_key_order():
    from starlib.ai_chat.config_version import digest

    a = digest({"x": 1, "y": {"b": "中文", "a": [1, 2]}})

    assert re.fullmatch(r"[0-9a-f]{12}", a)
    assert a == digest({"y": {"a": [1, 2], "b": "中文"}, "x": 1})
    assert a != digest({"x": 1, "y": {"b": "中文", "a": [2, 1]}})


def register(base: dict, supplement: str | None, serves: bool) -> str:
    from starlib.ai_chat import config_version

    try:
        return config_version.register(base, supplement, serves)
    finally:
        sqldb.release_session()


def make_base() -> dict:
    return {"persona": f"P {uuid4()}", "request_limit": 5}


def test_register_stores_snapshot_and_both_levels():
    from starlib.ai_chat.config_version import digest

    base = make_base()

    full = register(base, "補充", True)
    row = version_row(full)

    assert row["base_version"] == digest(base)
    assert row["snapshot"] == {**base, "supplement": "補充", "serves_mcserver": True}
    assert row["first_seen_at"] is not None


def test_register_distinguishes_supplement_and_mcserver_only_in_full_version():
    base = make_base()
    results = [register(base, s, m) for s, m in ((None, False), (None, True), ("甲", False), ("乙", False))]

    assert len(set(results)) == 4
    assert len({version_row(v)["base_version"] for v in results}) == 1
    assert register(base, "甲", False) == results[2]


def test_register_keeps_first_seen():
    base = make_base()
    full = register(base, None, False)
    first = version_row(full)["first_seen_at"]

    assert register(base, None, False) == full
    assert version_row(full)["first_seen_at"] == first


class BrokenDB:
    """任何寫入都失敗的 `sqldb`。"""

    def __init__(self):
        self.touched = 0

    def release_session(self):
        pass

    def __getattr__(self, name):
        self.touched += 1
        raise RuntimeError("db down")


def test_register_db_failure_still_returns_version_and_retries_later(monkeypatch, caplog):
    from starlib.ai_chat import config_version

    base = make_base()
    with monkeypatch.context() as m:
        m.setattr(config_version, "sqldb", BrokenDB())
        failed = register(base, None, False)

    assert re.fullmatch(r"[0-9a-f]{12}", failed)
    assert any(r.levelname in ("ERROR", "WARNING") for r in caplog.records)
    # 沒寫成功的不能記成寫過了
    assert register(base, None, False) == failed
    assert version_row(failed)["snapshot"]["persona"] == base["persona"]


def test_register_written_version_is_not_queried_again(monkeypatch):
    from starlib.ai_chat import config_version

    base = make_base()
    full = register(base, None, False)
    broken = BrokenDB()
    monkeypatch.setattr(config_version, "sqldb", broken)

    assert register(base, None, False) == full
    assert broken.touched == 0


# ── 管線寫入的版本 ────────────────────────────────────────


def test_same_settings_give_same_version(chat):
    assert versions(chat) == versions(chat)


def test_snapshot_contents(chat, real_persona):
    from starlib.ai_chat.config_version import digest

    from starDiscord.ai_chat import agent, pipeline
    from starDiscord.ai_chat.agent import reply_agent

    set_supplement(chat.guild.id, "說話溫柔一點")
    full, base = versions(chat)
    snapshot = version_row(full)["snapshot"]

    assert set(snapshot) == SNAPSHOT_KEYS
    assert snapshot["persona"] == agent.persona._persona()
    assert snapshot["supplement"] == "說話溫柔一點"
    assert snapshot["serves_mcserver"] is False
    assert snapshot["model"] == model.MODEL_NAME
    assert snapshot["chat_timeout"] == model.CHAT_TIMEOUT_SECONDS
    assert snapshot["request_limit"] == agent.REQUEST_LIMIT == pipeline.REQUEST_LIMIT == 5
    dumped = json.dumps(snapshot, ensure_ascii=False)
    for value in (
        agent.SETTING_RULES,
        agent.MCSERVER_RULES,
        agent.NO_MCSERVER_RULE,
        persona.SUPPLEMENT_HEADING,
        persona.SUPPLEMENT_PREAMBLE,
    ):
        assert json.dumps(value, ensure_ascii=False)[1:-1] in dumped
    for tool in reply_agent._function_toolset.tools.values():
        assert tool.name in dumped
        assert json.dumps(tool.description, ensure_ascii=False)[1:-1] in dumped
    assert "BLOCK_MEDIUM_AND_ABOVE" in dumped
    assert base == digest({k: v for k, v in snapshot.items() if k not in ("supplement", "serves_mcserver")})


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


CHANGES = {
    "persona_md": _change_persona_file,
    "setting_rules": _change_agent_constant("SETTING_RULES"),
    "mcserver_rules": _change_agent_constant("MCSERVER_RULES"),
    "no_mcserver_rule": _change_agent_constant("NO_MCSERVER_RULE"),
    "supplement_heading": _change_persona_constant("SUPPLEMENT_HEADING"),
    "supplement_preamble": _change_persona_constant("SUPPLEMENT_PREAMBLE"),
    "safety": _change_safety,
    "model_name": _change_model_name,
    "chat_timeout": _change_timeout,
    "tool_description": _change_tool_description,
}


@pytest.mark.parametrize("what", CHANGES)
def test_changing_a_shared_setting_changes_both_versions(chat, persona_file, monkeypatch, what):
    before = versions(chat)

    CHANGES[what](monkeypatch, persona_file)
    restart()
    after = versions(chat)

    assert after[0] != before[0]
    assert after[1] != before[1]


def test_changing_supplement_changes_only_full_version(chat, real_persona):
    before = versions(chat)

    set_supplement(chat.guild.id, "多用敬語")
    after = versions(chat)

    assert after[0] != before[0]
    assert after[1] == before[1]
    assert version_row(after[0])["snapshot"]["supplement"] == "多用敬語"


def test_guilds_differing_only_in_supplement_share_base(chat, real_persona):
    other = chat.new_guild()
    set_supplement(chat.guild.id, "甲")
    set_supplement(other.guild.id, "乙")

    first, second = versions(chat), versions(other)

    assert first[0] != second[0]
    assert first[1] == second[1]


def test_guilds_differing_only_in_mcserver_share_base(chat, mcserver_guild):
    other = chat.new_guild()
    mcserver_guild(other.guild.id)

    first, second = versions(chat), versions(other)

    assert first[0] != second[0]
    assert first[1] == second[1]
    assert version_row(second[0])["snapshot"]["serves_mcserver"] is True


def test_version_write_failure_does_not_block_reply(chat, real_persona, monkeypatch):
    from starlib.ai_chat import config_version

    set_supplement(chat.guild.id, f"只有這個測試用 {uuid4()}")
    monkeypatch.setattr(config_version, "sqldb", BrokenDB())

    result = run_pipeline(chat)

    result.message.reply.assert_awaited_once()
    result.message.add_reaction.assert_not_awaited()
    assert result.row["outcome"] == "replied"
    assert len(result.row["config_version"]) == 12
