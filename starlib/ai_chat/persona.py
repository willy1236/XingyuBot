"""星羽的角色設定（system prompt）。"""

from __future__ import annotations

from functools import cache
from pathlib import Path

# persona.md 不進 repo，只放在本機與正式機；範本是同目錄的 persona.example.md。
PERSONA_PATH = Path(__file__).with_name("persona.md")


@cache
def _persona() -> str:
    if not PERSONA_PATH.is_file():
        raise FileNotFoundError(
            f"找不到星羽的角色設定 {PERSONA_PATH}：請從同目錄的 persona.example.md 複製一份成 persona.md 並填入角色內容"
        )
    return PERSONA_PATH.read_text(encoding="utf-8")


def system_prompt(guild_id: int) -> str:
    """該伺服器的角色設定；A-05 起加上伺服器補充。"""
    return _persona()
