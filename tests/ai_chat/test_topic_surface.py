"""A-22：分析告知、`/memory` 的說明文字、排程 job 與 `names_of`。

不能自動測：中文用戶端的畫面；`debug_mode` 以外的實際排程觸發。
"""

from __future__ import annotations

import ast
import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from starlib import sclient
from tests.ai_chat.analytics import (  # noqa: F401  pytest fixtures
    chat,  # noqa: F401
    mention,
    persona_file,
    run_pipeline,
)
from tests.ai_chat.fakes import call_rendered_text, next_id
from tests.ai_chat.test_memory_cmd import add_memory, command, make_ctx, new_user, run, user  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
LOG_NOTICE = "對話紀錄保留 30 天，供管理用途"
ANALYSIS_NOTICE = "對話內容會整理成分析摘要，保留 180 天"


# ── 告知 ──────────────────────────────────────────────────


def reply_text(result) -> str:
    return result.message.reply.await_args.args[0]


def test_first_reply_shows_both_notices_once(chat, real_notices):
    real_notices.append(chat.member.id)

    first = reply_text(run_pipeline(chat))
    second = reply_text(run_pipeline(chat))

    assert f"-# {LOG_NOTICE}" in first and f"-# {ANALYSIS_NOTICE}" in first
    assert LOG_NOTICE not in second and ANALYSIS_NOTICE not in second


def test_member_who_saw_log_notice_still_gets_analysis_notice(chat, real_notices):
    from starlib.ai_chat import notices

    real_notices.append(chat.member.id)
    notices.take_notices(chat.member.id, {"log_retention"})

    first = reply_text(run_pipeline(chat))
    second = reply_text(run_pipeline(chat))

    assert ANALYSIS_NOTICE in first and LOG_NOTICE not in first
    assert ANALYSIS_NOTICE not in second


def test_notice_text():
    from starlib.ai_chat import notices

    assert notices.TEXTS["analysis_retention"] == ANALYSIS_NOTICE


# ── /memory ──────────────────────────────────────────────


@pytest.mark.usefixtures("real_memory")
@pytest.mark.parametrize("has_memory", [True, False], ids=["with_memory", "empty"])
def test_memory_view_shows_both_retention_notes(bot, user, has_memory):
    if has_memory:
        add_memory(user, 1, "喜歡貓")
    ctx = make_ctx(bot, user)

    run(bot, "view", ctx)

    shown = "\n".join(call_rendered_text(c) for c in ctx.respond.await_args_list)
    assert LOG_NOTICE in shown and ANALYSIS_NOTICE in shown


@pytest.mark.usefixtures("real_memory")
def test_memory_off_says_conversations_are_not_analyzed(bot, user):
    ctx = make_ctx(bot, user)

    run(bot, "off", ctx)

    assert "對話也不納入分析" in call_rendered_text(ctx.respond.await_args)
    assert "對話也不納入分析" in command("off").description


# ── 排程 ──────────────────────────────────────────────────


def add_job_call(job: str) -> tuple[str, dict]:
    """`add_job(job, trigger, ...)`，或要憑證的 `_add_job(credential, job, trigger, ...)`。"""
    tree = ast.parse((ROOT / "starDiscord/cmds/task.py").read_text(encoding="utf-8"))
    calls = [
        (node, 0 if node.func.attr == "add_job" else 1)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("add_job", "_add_job")
        and len(node.args) > (0 if node.func.attr == "add_job" else 1)
        and isinstance(node.args[0 if node.func.attr == "add_job" else 1], ast.Name)
        and node.args[0 if node.func.attr == "add_job" else 1].id == job
    ]
    assert len(calls) == 1, f"task.py 要以 add_job({job}, ...) 註冊一次"
    call, at = calls[0]
    kwargs = {}
    for kw in call.keywords:
        try:
            kwargs[kw.arg] = ast.literal_eval(kw.value)
        except ValueError:
            pass
    return ast.literal_eval(call.args[at + 1]), kwargs


def test_analyze_job_every_3_minutes():
    trigger, kwargs = add_job_call("analyze_ai_topics")

    assert (trigger, kwargs.get("minutes")) == ("interval", 3) or (trigger, kwargs.get("minute")) == ("cron", "*/3")
    assert (kwargs["max_instances"], kwargs["coalesce"], kwargs["misfire_grace_time"]) == (1, True, 90)


def test_purge_job_daily_0430():
    trigger, kwargs = add_job_call("purge_ai_topic")

    assert (trigger, kwargs["hour"], kwargs["minute"]) == ("cron", 4, 30)


def test_purge_job_calls_purge_expired_and_swallows_errors(monkeypatch):
    from starlib.ai_chat import topics

    task = importlib.import_module("starDiscord.cmds.task")
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("db down")

    monkeypatch.setattr(topics, "purge_expired", boom)

    asyncio.run(task.purge_ai_topic())

    assert calls == [1]


def test_analyze_job_names_members_from_bot_cache(monkeypatch):
    """`names_of` 回顯示名稱、全域名稱與帳號名稱；離開伺服器的成員改從 `bot.get_user` 取。"""
    from starlib.ai_chat import topics

    task = importlib.import_module("starDiscord.cmds.task")
    present, left, unknown, guild_id = next_id(), next_id(), next_id(), next_id()
    member = SimpleNamespace(display_name="伺服器暱稱", global_name="全域名", name="account_a")
    gone = SimpleNamespace(display_name="離開的人", global_name="離開的人", name="account_b")
    guild = MagicMock(spec=discord.Guild)
    guild.get_member = lambda uid: member if uid == present else None
    bot = MagicMock()
    bot.get_guild = lambda gid: guild if gid == guild_id else None
    bot.get_user = lambda uid: gone if uid == left else None
    monkeypatch.setattr(sclient, "bot", bot)
    seen = {}

    async def run_once(names_of):
        seen.update({uid: names_of(guild_id, uid) for uid in (present, left, unknown)})

    monkeypatch.setattr(topics, "run_once", AsyncMock(side_effect=run_once))

    asyncio.run(task.analyze_ai_topics())

    assert set(seen[present]) == {"伺服器暱稱", "全域名", "account_a"}
    assert set(seen[left]) == {"離開的人", "account_b"}
    assert seen[unknown] == []
