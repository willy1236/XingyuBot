"""把觸發訊息的回覆鏈與頻道近況組成送給模型的對話文字。"""

from __future__ import annotations

import re

import discord

#: 回覆鏈最多往上幾層；沒在快取的每層要一次 fetch_message
MAX_CHAIN = 50
HISTORY_LIMIT = 20

TRIGGER_MARK = "【觸發訊息】"
REPLIED_MARK = "【觸發訊息回覆的訊息】"

_CHANNEL_OR_ROLE = re.compile(r"(<(?:#|@&)\d+>)")


async def build(message: discord.Message, parent: discord.Message | None = None) -> str:
    """`parent` 是呼叫端已經取得的 `parent_of(message)`，傳入就不再 fetch 一次。"""
    chain = await reply_chain(message, parent)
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


async def reply_chain(message: discord.Message, parent: discord.Message | None = None) -> list[discord.Message]:
    """觸發訊息往上的回覆鏈，近到遠；遇到刪除或讀不到就停。"""
    chain: list[discord.Message] = []
    current = message
    for _ in range(MAX_CHAIN):
        if parent is None:
            parent = await parent_of(current)
        if parent is None:
            break
        chain.append(parent)
        current, parent = parent, None
    return chain


async def parent_of(message: discord.Message) -> discord.Message | None:
    """訊息回覆的那則訊息；優先用快取的 resolved，否則 fetch。"""
    ref = message.reference
    # 轉發訊息也帶 reference，但不是回覆
    if ref is None or ref.message_id is None or ref.type == discord.MessageReferenceType.forward:
        return None
    if isinstance(ref.resolved, discord.Message):
        return ref.resolved
    if isinstance(ref.resolved, discord.DeletedReferencedMessage):
        return None
    try:
        return await message.channel.fetch_message(ref.message_id)
    except discord.HTTPException:
        return None


def _content(m: discord.Message) -> str:
    """像 `clean_content` 把 mention 換成名稱，但頻道與身分組後面保留原始 mention：設定類 tool 要靠它取得 ID。

    不能對整段套 `escape_mentions`，它會把 `<@&id>` 打斷，模型就無法原樣輸出。
    """
    members = {str(u.id): f"@{u.display_name}" for u in m.mentions}
    parts = _CHANNEL_OR_ROLE.split(m.content)
    for i, part in enumerate(parts):
        if i % 2:
            target = int(part.strip("<#@&>"))
            if part.startswith("<#"):
                found, sign = m.guild.get_channel_or_thread(target), "#"
            else:
                found, sign = m.guild.get_role(target), "@"
            if found is not None:
                parts[i] = f"{discord.utils.escape_mentions(sign + found.name)} {part}"
        else:
            part = re.sub(r"<@!?(\d+)>", lambda ref: members.get(ref[1], ref[0]), part)
            parts[i] = discord.utils.escape_mentions(part)
    return "".join(parts)


def format_message(m: discord.Message) -> str:
    text = _content(m)
    for embed in m.embeds:
        embed_text = "：".join(t for t in (embed.title, embed.description) if t)
        if embed_text:
            text = f"{text}\n（嵌入訊息）{embed_text}" if text else f"（嵌入訊息）{embed_text}"
    return f"[{m.author.display_name} ({m.author.id})] {text}"
