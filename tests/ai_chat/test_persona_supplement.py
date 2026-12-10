"""A-05：伺服器人格補充說明的驗證、讀寫與 system prompt 組合（真的測試資料庫，全域 `sqldb`）。"""

from __future__ import annotations

import pytest

from starlib.ai_chat import persona
from tests.ai_chat.fakes import next_guild_id

PERSONA = "# 星羽\n\n測試用的角色設定。\n"


@pytest.fixture
def guild_id():
    gid = next_guild_id()
    yield gid
    persona.set_supplement(gid, None)


@pytest.fixture(autouse=True)
def fake_persona(tmp_path, monkeypatch):
    path = tmp_path / "persona.md"
    path.write_text(PERSONA, encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield
    persona._persona.cache_clear()


class TestValidate:
    def test_500_chars_ok(self):
        assert persona.validate_supplement("字" * 500) is None

    def test_501_chars_rejected(self):
        assert persona.validate_supplement("字" * 501) == "補充說明不能超過 500 字"

    def test_surrounding_whitespace_not_counted(self):
        assert persona.validate_supplement("  " + "字" * 500 + "\n ") is None

    @pytest.mark.parametrize("text", ["", "   ", "\n\t "])
    def test_blank_rejected(self, text):
        assert persona.validate_supplement(text) == "補充說明不能是空的，要清除請用 /ai persona clear"


class TestReadWrite:
    def test_none_when_unset(self, guild_id):
        assert persona.get_supplement(guild_id) is None

    def test_set_get_overwrite_clear(self, guild_id):
        persona.set_supplement(guild_id, "  叫大家旅人  ")
        assert persona.get_supplement(guild_id) == "叫大家旅人"
        persona.set_supplement(guild_id, "叫大家夥伴")
        assert persona.get_supplement(guild_id) == "叫大家夥伴"
        persona.set_supplement(guild_id, None)
        assert persona.get_supplement(guild_id) is None

    def test_clear_when_unset_is_noop(self, guild_id):
        persona.set_supplement(guild_id, None)
        assert persona.get_supplement(guild_id) is None


class TestSetIf:
    def test_insert_when_originally_none(self, guild_id):
        assert persona.set_supplement_if(guild_id, None, "新的") == 1
        assert persona.get_supplement(guild_id) == "新的"

    def test_insert_conflicts_when_row_exists(self, guild_id):
        persona.set_supplement(guild_id, "別人寫的")
        assert persona.set_supplement_if(guild_id, None, "新的") == 0
        assert persona.get_supplement(guild_id) == "別人寫的"

    def test_update_when_original_matches(self, guild_id):
        persona.set_supplement(guild_id, "舊的")
        assert persona.set_supplement_if(guild_id, "舊的", "新的") == 1
        assert persona.get_supplement(guild_id) == "新的"

    def test_update_conflicts_when_changed(self, guild_id):
        persona.set_supplement(guild_id, "別人改過")
        assert persona.set_supplement_if(guild_id, "舊的", "新的") == 0
        assert persona.get_supplement(guild_id) == "別人改過"

    def test_clear_when_original_matches(self, guild_id):
        persona.set_supplement(guild_id, "舊的")
        assert persona.set_supplement_if(guild_id, "舊的", None) == 1
        assert persona.get_supplement(guild_id) is None

    def test_clear_conflicts_when_changed(self, guild_id):
        persona.set_supplement(guild_id, "別人改過")
        assert persona.set_supplement_if(guild_id, "舊的", None) == 0
        assert persona.get_supplement(guild_id) == "別人改過"

    def test_none_to_none(self, guild_id):
        assert persona.set_supplement_if(guild_id, None, None) == 1
        persona.set_supplement(guild_id, "有了")
        assert persona.set_supplement_if(guild_id, None, None) == 0


class TestSystemPrompt:
    def test_only_persona_without_supplement(self, guild_id):
        assert persona.system_prompt(guild_id) == PERSONA

    def test_supplement_appended_after_persona_with_precedence_note(self, guild_id):
        persona.set_supplement(guild_id, "這裡的成員都叫旅人")
        prompt = persona.system_prompt(guild_id)
        assert prompt.startswith(PERSONA.rstrip())
        section = prompt[len(PERSONA.rstrip()) :]
        assert "本伺服器的補充說明" in section
        assert "以上面的共用設定為準" in section
        assert section.rstrip().endswith("這裡的成員都叫旅人")

    def test_back_to_persona_after_clear(self, guild_id):
        persona.set_supplement(guild_id, "這裡的成員都叫旅人")
        persona.set_supplement(guild_id, None)
        assert persona.system_prompt(guild_id) == PERSONA
