"""設定變更提案的紀錄（`ai_proposal`）。同步函式，由呼叫端放在 thread 上執行。

成功指標（用對話完成的設定次數）直接以 SQL 查這張表，不另做查詢函式。
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import update
from sqlmodel import col

from starlib.database import AIProposal, sqldb
from starlib.utils import nowtz

type ProposalStatus = Literal["applied", "cancelled", "expired"]


def record_pending(guild_id: int, channel_id: int, user_id: int, message_id: int, items: list[dict[str, Any]]) -> None:
    """貼出提案後寫一筆 `pending`。"""
    try:
        sqldb.session.add(
            AIProposal(
                guild_id=guild_id,
                channel_id=channel_id,
                user_id=user_id,
                message_id=message_id,
                items=items,
                status="pending",
            )
        )
        sqldb.commit()
    except BaseException:
        sqldb.session.rollback()
        raise


def finish(message_id: int, status: ProposalStatus, items: list[dict[str, Any]] | None = None) -> None:
    """把該訊息的 `pending` 提案改成最終狀態；`items` 非 None 時一併覆寫（確認後帶各項結果）。"""
    values: dict[str, Any] = {"status": status, "decided_at": nowtz()}
    if items is not None:
        values["items"] = items
    stmt = (
        update(AIProposal)
        .where(col(AIProposal.message_id) == message_id, col(AIProposal.status) == "pending")
        .values(**values)
    )
    try:
        sqldb.session.execute(stmt)
        sqldb.commit()
    except BaseException:
        sqldb.session.rollback()
        raise
