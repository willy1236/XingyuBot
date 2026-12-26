"""相處方式的型別與上限，以及名稱比對。不碰 DB：成員資料與提示組合共用。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Tone = Literal["teasing", "gentle", "serious"]
TONE_WORDS: dict[Tone, str] = {"teasing": "嗆", "gentle": "溫柔", "serious": "正經"}
MAX_ADDRESS = 12
MAX_JOKE = 60


@dataclass(frozen=True)
class Change:
    """一次抽取要套用的變更。`forget_jokes` 是梗的原文。有新值時忽略同一欄的 `forget_*`。"""

    address: str | None = None
    forget_address: bool = False
    tone: Tone | None = None
    forget_tone: bool = False
    add_jokes: tuple[str, ...] = ()
    forget_jokes: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self != Change()


@dataclass(frozen=True)
class Style:
    """某成員在某伺服器目前的相處方式。"""

    address: str | None = None
    tone: Tone | None = None
    jokes: tuple[str, ...] = ()


def spellings(name: str) -> tuple[str, ...]:
    """比對一個名稱或稱呼時要找的寫法，搭配忽略大小寫；話題分析遮蔽、對話紀錄的位置與事實過濾共用。

    少於 2 個字的會命中一般文字，不比對。casefold 會改字形（ß → ss），忽略大小寫認不得兩者相同，所以兩種都找。
    """
    return tuple(dict.fromkeys((name, name.casefold()))) if len(name) >= 2 else ()


def find_names[T](text: str, names: Mapping[str, T]) -> list[tuple[int, int, T]]:
    """`text` 裡出現的名稱：忽略大小寫、長的優先、不重疊。回傳（起點, 長度, 該名稱對應的值）。"""
    values: dict[str, T] = {}
    for name, value in names.items():
        for spelling in spellings(name):
            values.setdefault(spelling, value)
    if not values:
        return []
    ordered = sorted(values, key=len, reverse=True)
    pattern = re.compile("|".join(f"({re.escape(s)})" for s in ordered), re.IGNORECASE)
    return [(m.start(), len(m[0]), values[ordered[m.lastindex - 1]]) for m in pattern.finditer(text)]  # type: ignore[operator]
