"""A-06：repo 內不得出現真實 Discord ID。

真實 ID 的清單不能進 repo，所以只靠規則判斷：
- 17～20 位連續數字一律視為疑似真實 ID，只有兩個明確數值例外；
- 測試與 E2E 內的 16 位假 ID 必須是 91 開頭系列。
失敗訊息只印檔案、行號與位數，不印數值，避免 CI log 洩漏。
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# 以數值比對，不綁檔案：bigint 上限，與後台預覽用的示意成員 ID
ALLOWED_LONG_NUMBERS = {"9223372036854775807", "100000000000000000"}
# 2^53（測試「大於 2^53 的 ID 不失真」用）與全 0 的 ZeroTier 網路代號不是 ID
ALLOWED_16_DIGIT_NUMBERS = {"9007199254740992", "0000000000000000"}
FAKE_ID_PREFIX = "91"

LONG_RE = re.compile(rb"(?<![0-9])[0-9]{17,20}(?![0-9])")
SIXTEEN_RE = re.compile(rb"(?<![0-9])[0-9]{16}(?![0-9])")


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout
    names = [n for n in out.decode().split("\0") if n and n != "uv.lock"]
    return [ROOT / n for n in names if (ROOT / n).is_file()]


def find_violations(files: list[Path], pattern: re.Pattern[bytes], allowed: set[str], *, must_start: str = "") -> list[str]:
    hits = []
    for path in files:
        data = path.read_bytes()
        for m in pattern.finditer(data):
            value = m.group().decode()
            if value in allowed or (must_start and value.startswith(must_start)):
                continue
            line = data.count(b"\n", 0, m.start()) + 1
            hits.append(f"{path.relative_to(ROOT).as_posix()}:{line} ({len(value)} 位)")
    return hits


def test_tracked_files_contain_no_17_to_20_digit_numbers_except_allowlist():
    hits = find_violations(tracked_files(), LONG_RE, ALLOWED_LONG_NUMBERS)
    assert not hits, "出現 17～20 位連續數字（疑似真實 ID）：\n" + "\n".join(hits)


def test_fake_ids_in_tests_and_e2e_are_16_digit_91_series():
    files = [p for p in tracked_files() if p.relative_to(ROOT).parts[0] in ("tests", "e2e")]
    hits = find_violations(files, SIXTEEN_RE, ALLOWED_16_DIGIT_NUMBERS, must_start=FAKE_ID_PREFIX)
    assert not hits, "測試或 E2E 內的 16 位數字不是 91 開頭的假 ID：\n" + "\n".join(hits)


@pytest.mark.parametrize(
    "text, expect_hit",
    [
        (b"id = 910000000000000001", True),  # 18 位
        (b"id = 910000000000000000001", False),  # 21 位不在 17～20 位的規則內
        (b"id = 9223372036854775807", False),  # 允許的 bigint 上限
        (b"id = 9100000000000001", False),  # 16 位不屬於這條規則
    ],
)
def test_long_number_rule_flags_a_newly_added_id(tmp_path, text, expect_hit):
    f = tmp_path / "sample.py"
    f.write_bytes(text)
    hits = []
    for m in LONG_RE.finditer(f.read_bytes()):
        if m.group().decode() not in ALLOWED_LONG_NUMBERS:
            hits.append(m.group())
    assert bool(hits) is expect_hit


def test_trpg_plot_choice_has_no_maintainer_name():
    import discord

    from starDiscord.cmds import command

    class Ctx:
        options = {"故事id": None}

    import asyncio

    choices = asyncio.run(command.trpg_plot_autocomplete(Ctx()))
    assert [c.name if isinstance(c, discord.OptionChoice) else c for c in choices] == ["劇情開始：米爾"]
