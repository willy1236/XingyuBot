"""把觸發訊息的回覆鏈與頻道近況組成送給模型的對話文字。"""

from __future__ import annotations

import discord

#: 回覆鏈最多往上幾層；沒在快取的每層要一次 fetch_message
MAX_CHAIN = 50
HISTORY_LIMIT = 20

TRIGGER_MARK = "【觸發訊息】"
REPLIED_MARK = "【觸發訊息回覆的訊息】"


async def build(message: discord.Message) -> str:
    chain = await reply_chain(message)
    seen: dict[int, discord.Message] = {m.id: m for m in chain}
    seen[message.id] = message
    async for m in message.channel.history(limit=HISTORY_LIMIT, before=message):
        seen.setdefault(m.id, m)
    replied_id = chain[0].id if chain else None
    lines = []
    for m in sorted(seen.values(), key=lambda m: m.created_at):
        mark = TRIGGER_MARK if m.id == message.id else REPLIED_MARK if m.id == replied_id else ""
        lines.append(f"{mark}{format_message(m)}")
    return "\n".join(lines)


async def reply_chain(message: discord.Message) -> list[discord.Message]:
    """觸發訊息往上的回覆鏈，近到遠；遇到刪除或讀不到就停。"""
    chain: list[discord.Message] = []
    current = message
    for _ in range(MAX_CHAIN):
        parent = await parent_of(current)
        if parent is None:
            break
        chain.append(parent)
        current = parent
    return chain


async def parent_of(message: discord.Message) -> discord.Message | None:
    """訊息回覆的那則訊息；優先用快取的 resolved，否則 fetch。"""
    ref = message.reference
    if ref is None or ref.message_id is None:
        return None
    if isinstance(ref.resolved, discord.Message):
        return ref.resolved
    if isinstance(ref.resolved, discord.DeletedReferencedMessage):
        return None
    try:
        return await message.channel.fetch_message(ref.message_id)
    except discord.HTTPException:
        return None


def format_message(m: discord.Message) -> str:
    text = m.clean_content
    for embed in m.embeds:
        embed_text = "：".join(t for t in (embed.title, embed.description) if t)
        if embed_text:
            text = f"{text}\n（嵌入訊息）{embed_text}" if text else f"（嵌入訊息）{embed_text}"
    return f"[{m.author.display_name} ({m.author.id})] {text}"
