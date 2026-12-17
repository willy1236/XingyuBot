"""A-01 驗收：擁有者與署名由環境變數提供，缺必填設定時 Discord 啟動失敗。

驗規格（docs/tickets/public-ready-config.md A-01）：
- Discord 進入點缺 `OWNER_IDS`（沒設或空清單）時啟動失敗並指出缺哪個鍵，Twitch 與腳本不受影響
- 彩蛋兩個鍵只設一個時設定載入失敗
- `MAINTAINER_NAME` 與指令連結的顯示
- 原始碼沒有 `happycamp_guild[0]`

不在這裡：擁有者判斷與空的主伺服器（E2E，見 e2e/scenarios/owner_settings.py）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from starlib.settings import AppSettings
from tests.runtime import harness as h

ROOT = Path(__file__).resolve().parents[2]

# ── 必填檢查 ──────────────────────────────────────────────


@pytest.mark.parametrize("owner_ids", [None, "[]"], ids=["not-set", "empty-list"])
def test_discord_startup_without_owner_ids_exits_1_and_names_the_setting(owner_ids):
    with h.child_database() as db:
        run = h.run_python(["-c", h._PRELUDE + 'init("DISCORD")'], h.child_env(db, OWNER_IDS=owner_ids))

        assert run.returncode == 1, run.tail()
        assert run.log_line("OWNER_IDS"), f"log 沒有指出缺 OWNER_IDS\n{run.tail()}"


def test_owner_ids_is_required_only_by_the_discord_entry_point():
    with h.child_database() as db:
        for entry in ("TWITCH", "SCRIPT"):
            run = h.run_python(["-c", h._PRELUDE + f'init("{entry}")'], h.child_env(db, OWNER_IDS=None))
            assert run.returncode == 0, f"{entry} 不該因為沒有 OWNER_IDS 失敗\n{run.tail()}"
        # 對照：同一個資料庫設了 OWNER_IDS，Discord 進入點可以起來，上面的失敗才確實是因為缺 OWNER_IDS
        run = h.run_python(["-c", h._PRELUDE + 'init("DISCORD")'], h.child_env(db))
        assert run.returncode == 0, run.tail()


# ── 彩蛋兩個鍵同有或同無 ──────────────────────────────────────────────

_REQUIRED = {
    "ZEROTIER_NETWORK_ID": "0000000000000000",
    "TASK_REPORT": 1,
    "FEEDBACK_CHANNEL": 2,
    "ERROR_REPORT": 3,
    "REPORT_CHANNEL": 4,
    "DM_CHANNEL": 5,
    "MENTIONED_CHANNEL": 6,
    "MENTION_EVERYONE_CHANNEL": 7,
    "VIP_ADMIN_CHANNEL": 8,
    "AUTH_SERVICE_KEY": "unit-key",
}


def _settings(**values) -> AppSettings:
    return AppSettings(_env_file=None, **{**_REQUIRED, **values})  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("given", "missing"),
    [
        ({"EASTER_EGG_BOT_ID": 9100000000000601}, "EASTER_EGG_FOOTER"),
        ({"EASTER_EGG_FOOTER": "測試頁尾"}, "EASTER_EGG_BOT_ID"),
    ],
    ids=["only-bot-id", "only-footer"],
)
def test_easter_egg_settings_must_be_given_together(given, missing):
    with pytest.raises(ValidationError) as excinfo:
        _settings(**given)

    assert missing in str(excinfo.value)


def test_easter_egg_settings_accept_both_or_neither():
    assert _settings().EASTER_EGG_BOT_ID is None
    both = _settings(EASTER_EGG_BOT_ID=9100000000000601, EASTER_EGG_FOOTER="測試頁尾")
    assert (both.EASTER_EGG_BOT_ID, both.EASTER_EGG_FOOTER) == (9100000000000601, "測試頁尾")


# ── 署名與指令連結 ──────────────────────────────────────────────

_ABOUT = """
from types import SimpleNamespace
from starDiscord.bot import DiscordBot

commands = COMMANDS
stub = SimpleNamespace(
    user=SimpleNamespace(name="測試機器人", display_avatar=SimpleNamespace(url="https://example.test/a.png")),
    get_application_command=lambda name: commands.get(name),
)
embed = DiscordBot.about_embed(stub)
"""


def _about(maintainer: str | None, commands: dict[str, str | None]) -> tuple[str, dict[str, str]]:
    """在乾淨的 process 呼叫 `about_embed`；commands 是「指令名稱 → 該指令的 mention（None 代表沒註冊）」。"""
    registered = {
        name: f"SimpleNamespace(mention={mention!r})" if mention else "None" for name, mention in commands.items()
    }
    table = "{" + ", ".join(f"{name!r}: {value}" for name, value in registered.items()) + "}"
    code = _ABOUT.replace("COMMANDS", table)
    return code, h.child_env(None, MAINTAINER_NAME=maintainer)


def test_about_embed_footer_shows_the_maintainer_name_only_when_configured():
    code, env = _about("測試維護者", {})
    h.snippet(code + "assert '測試維護者' in (embed.footer.text or ''), embed.footer.text", env)

    code, env = _about(None, {})
    h.snippet(code + "assert '威立' not in (embed.footer.text or ''), embed.footer.text", env)


def test_about_embed_links_come_from_registered_commands_and_fall_back_to_plain_text():
    help_mention, feedback_mention = "</help:9100000000000701>", "</feedback:9100000000000702>"
    code, env = _about(None, {"help": help_mention, "feedback": feedback_mention})
    h.snippet(
        code
        + f"""
text = embed.description
assert {help_mention!r} in text and {feedback_mention!r} in text, text
assert "1067700245015834638" not in text and "1067700244848058386" not in text, text
""",
        env,
    )

    code, env = _about(None, {"help": None, "feedback": feedback_mention})
    h.snippet(
        code
        + f"""
text = embed.description
assert "</help:" not in text and "/help" in text, text
assert {feedback_mention!r} in text, text
""",
        env,
    )

    code, env = _about(None, {"help": help_mention, "feedback": None})
    h.snippet(
        code
        + f"""
text = embed.description
assert "</feedback:" not in text and "/feedback" in text, text
assert {help_mention!r} in text, text
""",
        env,
    )


_INFO_SHARE = """
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from starDiscord.cmds import help as help_cmds

bot = SimpleNamespace(
    user=SimpleNamespace(name="測試機器人", display_avatar=SimpleNamespace(url="https://example.test/a.png"))
)
ctx = SimpleNamespace(respond=AsyncMock())
asyncio.run(help_cmds.help.info.callback(help_cmds.help(bot), ctx, "share"))
text = ctx.respond.await_args.kwargs["embed"].description
"""


def test_drive_help_names_the_maintainer_only_when_configured():
    h.snippet(
        _INFO_SHARE + "assert '請使用/drive' in text and '或洽測試維護者' in text, text",
        h.child_env(None, MAINTAINER_NAME="測試維護者"),
    )
    h.snippet(
        _INFO_SHARE + "assert '請使用/drive' in text and '或洽' not in text and '威立' not in text, text",
        h.child_env(None, MAINTAINER_NAME=None),
    )


# ── 原始碼掃描 ──────────────────────────────────────────────


def test_sources_do_not_index_the_first_happycamp_guild_directly():
    offenders = [
        f"{path.relative_to(ROOT)}:{number}"
        for folder in ("starDiscord", "starServer")
        for path in (ROOT / folder).rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "happycamp_guild[0]" in line
    ]

    assert not offenders, f"請改用 main_guild_id()：{offenders}"
