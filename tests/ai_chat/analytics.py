"""A-20～A-23 驗收測試共用：跑一次管線並讀回對話紀錄、模型腳本、可前進的時鐘。

管線在 thread 用全域 `sqldb` 寫入，所以走真的測試資料庫，fixture 結束時刪掉自己寫的列。
`persona.md` 不進 repo，測試一律換成暫存檔。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy import text

from starlib import sqldb
from tests.ai_chat.fakes import make_channel, make_guild, make_member, make_message


@pytest.fixture
def persona_file(tmp_path, monkeypatch):
    """`persona.md` 換成暫存檔；回傳路徑。改檔後呼叫 `restart()` 模擬重啟。"""
    from starlib.ai_chat import persona

    path = tmp_path / "persona.md"
    path.write_text("# 測試角色\n\n你是測試用的角色。\n", encoding="utf-8")
    monkeypatch.setattr(persona, "PERSONA_PATH", path)
    persona._persona.cache_clear()
    yield path
    persona._persona.cache_clear()


def restart() -> None:
    """模擬 bot 重啟：清掉 process 內只算一次的角色設定與設定版本內容（`agent.config_base`）。"""
    from starDiscord.ai_chat import agent
    from starlib.ai_chat import persona

    persona._persona.cache_clear()
    agent.config_base.cache_clear()


@pytest.fixture
def chat(bot, enable_ai, persona_file, real_log):
    """開放 AI 的伺服器、頻道與成員；`chat.new_guild()` 再開一個伺服器。"""
    guild_ids: list[int] = []

    def new_guild():
        guild = make_guild(bot)
        enable_ai(guild.id)
        guild_ids.append(guild.id)
        channel = make_channel(guild)
        return SimpleNamespace(bot=bot, guild=guild, channel=channel, member=make_member(guild), new_guild=new_guild)

    scene = new_guild()
    yield scene
    with sqldb.engine.begin() as conn:
        conn.execute(text("DELETE FROM ai_chat.ai_message_log WHERE guild_id = ANY(:g)"), {"g": guild_ids})
        conn.execute(text("DELETE FROM ai_chat.ai_guild_persona WHERE guild_id = ANY(:g)"), {"g": guild_ids})
    sqldb.release_session()


def mention(scene, content: str = "你好"):
    return make_message(scene.channel, scene.member, f"{scene.bot.user.mention} {content}", mentions=[scene.bot.user])


def say(text_: str = "好喔", *, input_tokens: int = 10, output_tokens: int = 5) -> ModelResponse:
    return ModelResponse(
        parts=[TextPart(text_)], usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    )


def call_tools(*calls: tuple[str, dict], input_tokens: int = 10, output_tokens: int = 5) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart(name, args) for name, args in calls],
        usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def script(*steps):
    """依序回應的模型函式：每步是 `ModelResponse`、要丟的例外，或無參數的函式；用完後重複最後一步。"""
    remaining = list(steps)

    def fn(messages, info):
        step = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if callable(step) and not isinstance(step, BaseException):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step

    return fn


def run_pipeline(scene, fn=None, *, message=None) -> SimpleNamespace:
    """跑一次管線，回傳觸發訊息與它寫下的那筆紀錄（`row` 是欄位名到值的 dict）。"""
    from starDiscord.ai_chat.agent import reply_agent
    from starDiscord.ai_chat.pipeline import drain_background, handle_message

    message = message or mention(scene)

    async def go():
        await handle_message(scene.bot, message)
        await drain_background()

    with reply_agent.override(model=FunctionModel(fn or script(say()))):
        asyncio.run(go())
    return SimpleNamespace(message=message, row=log_row(message.id))


def log_row(trigger_message_id: int) -> dict:
    with sqldb.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM ai_chat.ai_message_log WHERE trigger_message_id = :id"), {"id": trigger_message_id}
        ).mappings()
        [row] = [dict(r) for r in rows]
    return row


class Clock:
    """真實時間加上可前進的偏移：替換模組的 `nowtz` 與 `time.monotonic`，不真的等。

    偏移只會往前（跨測試累加），模組記在記憶體的到期時間不會影響下一個測試。
    """

    _start = 0.0

    def __init__(self, monkeypatch, *nowtz_modules):
        from datetime import timedelta

        from starlib.utils import nowtz

        Clock._start += 10 * 86400
        self.offset = Clock._start
        real_monotonic = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + self.offset)
        self.now = lambda: nowtz() + timedelta(seconds=self.offset)
        for module in nowtz_modules:
            monkeypatch.setattr(module, "nowtz", self.now)

    def advance(self, seconds: float = 0, *, minutes: float = 0) -> None:
        step = seconds + minutes * 60
        self.offset += step
        Clock._start += step
