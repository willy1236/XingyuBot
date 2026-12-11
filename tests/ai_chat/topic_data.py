"""A-22、A-23 驗收測試共用的資料列：直接以 SQL 寫對話紀錄與話題（卡上的資料設計）。"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import text

from tests.ai_chat.fakes import next_id


def insert_log(
    conn,
    *,
    at: datetime,
    guild_id: int,
    channel_id: int,
    user_id: int,
    content: str = "你好",
    reply: str | None = "好喔",
    outcome: str = "replied",
    kind: str = "reply",
    topic_id: int | None = None,
    excluded: bool | None = None,
    failure_kind: str | None = None,
    tool_calls: list | None = None,
    config_version: str | None = None,
) -> int:
    """回傳紀錄 ID。`conn` 是 SQLAlchemy 的 Connection 或 Session。"""
    return conn.execute(
        text(
            "INSERT INTO ai_chat.ai_message_log (at, guild_id, channel_id, kind, trigger_message_id, "
            "trigger_author_id, trigger_content, reply_message_id, reply_content, outcome, topic_id, "
            "analysis_excluded, failure_kind, tool_calls, config_version) "
            "VALUES (:at, :g, :c, :kind, :tm, :u, :content, :rm, :reply, :outcome, :topic, :excluded, :failure, "
            "CAST(:tools AS jsonb), :version) RETURNING id"
        ),
        {
            "at": at,
            "g": guild_id,
            "c": channel_id,
            "kind": kind,
            "tm": next_id(),
            "u": user_id,
            "content": content,
            "rm": None if reply is None else next_id(),
            "reply": reply,
            "outcome": outcome,
            "topic": topic_id,
            "excluded": excluded,
            "failure": failure_kind,
            "tools": None if tool_calls is None else json.dumps(tool_calls),
            "version": config_version,
        },
    ).scalar_one()


def insert_topic(
    conn,
    *,
    ended_at: datetime,
    guild_id: int,
    channel_id: int,
    started_at: datetime | None = None,
    row_count: int = 1,
    status: str = "done",
    resolved: str | None = "yes",
    corrected: bool | None = False,
    dissatisfied: bool | None = False,
    category: str | None = "none",
    summary: str | None = "摘要",
    config_version: str | None = None,
    mixed: bool = False,
    analyzer_version: str | None = "analyzer00001",
) -> int:
    """回傳話題 ID。`status` 不是 done 時分析欄位一律 null。"""
    done = status == "done"
    return conn.execute(
        text(
            "INSERT INTO ai_chat.ai_topic (guild_id, channel_id, started_at, ended_at, row_count, exchange_count, "
            "config_version, mixed_version, analyzer_version, status, attempts, next_attempt_at, resolved, corrected, "
            "dissatisfied, category, summary, analyzed_at) "
            "VALUES (:g, :c, :start, :end, :rows, :ex, :version, :mixed, :analyzer, :status, 0, NULL, :resolved, "
            ":corrected, :dissatisfied, :category, :summary, :analyzed) RETURNING id"
        ),
        {
            "g": guild_id,
            "c": channel_id,
            "start": started_at or ended_at,
            "end": ended_at,
            "rows": row_count,
            "ex": row_count if done else 0,
            "version": config_version,
            "mixed": mixed,
            "analyzer": analyzer_version if done else None,
            "status": status,
            "resolved": resolved if done else None,
            "corrected": corrected if done else None,
            "dissatisfied": dissatisfied if done else None,
            "category": category if done else None,
            "summary": summary if done else None,
            "analyzed": ended_at if done else None,
        },
    ).scalar_one()
