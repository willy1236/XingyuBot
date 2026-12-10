"""其他成員問起某位成員時，查那位成員在本伺服器說過的事。"""

from __future__ import annotations

from pydantic_ai import RunContext, Tool

from starlib.ai_chat import memory

from .. import off_loop
from ..agent import ChatDeps

NO_DATA = "沒有這位成員在本伺服器的資料"


async def lookup_member_memory(ctx: RunContext[ChatDeps], user_id: str) -> str:
    """查詢某位成員在本伺服器聊天時說過、關於他自己的事。有人問起其他成員（喜好、近況等）時使用。

    Args:
        user_id: 要查詢的成員的 Discord 使用者 ID（對話紀錄裡名稱後面括號內的數字）
    """
    try:
        uid = int(user_id)
    except ValueError:
        return f"「{user_id}」不是有效的使用者 ID"
    found = await off_loop(memory.memories_in_guild, uid, ctx.deps.guild.id)
    if not found:
        return NO_DATA
    return "\n".join(f"- {m}" for m in found)


TOOLS = [Tool(lookup_member_memory)]
