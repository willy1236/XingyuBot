"""星羽的角色設定（system prompt）。"""

from __future__ import annotations

from functools import cache
from pathlib import Path

_PERSONA_PATH = Path(__file__).with_name("persona.md")


@cache
def _persona() -> str:
    return _PERSONA_PATH.read_text(encoding="utf-8")


def system_prompt(guild_id: int) -> str:
    """該伺服器的角色設定；A-05 起加上伺服器補充。"""
    return _persona()
