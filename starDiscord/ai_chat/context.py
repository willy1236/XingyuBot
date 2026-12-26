"""把觸發訊息的回覆鏈與頻道近況組成送給模型的對話文字。"""

from __future__ import annotations

import re

import discord

from starlib.ai_chat.prompt import CHANNEL_HEADING, CONVERSATION_HEADING

#: 回覆鏈最多往上幾層；沒在快取的每層要一次 fetch_message
MAX_CHAIN = 50
HISTORY_LIMIT = 20

TRIGGER_MARK = "【觸發訊息】"
REPLIED_MARK = "【觸發訊息回覆的訊息】"

_CHANNEL_OR_ROLE = re.compile(r"(<(?:#|@&)\d+>)")


async def build(message: discord.Message, parent: discord.Message | None = None) -> str:
    """`parent` 是呼叫端已經取得的 `parent_of(message)`，傳入就不再 fetch 一次。

    分成兩段，小模型才會把發話者與自己的來回當成要接著講的前文，而不是和閒聊混在一起的背景。
    """
    chain = await reply_chain(message, parent)
    seen: dict[int, discord.Message] = {m.id: m for m in chain}
    seen[message.id] = message
    async for m in message.channel.history(limit=HISTORY_LIMIT, before=message):
        seen.setdefault(m.id, m)
    ordered = sorted(seen.values(), key=lambda m: m.created_at)
    in_conversation = _conversation_ids(message, chain, ordered)
    replied_id = chain[0].id if chain else None
    conversation, channel = [], []
    for m in ordered:
        mark = TRIGGER_MARK if m.id == message.id else REPLIED_MARK if m.id == replied_id else ""
        (conversation if m.id in in_conversation else channel).append(f"{mark}{format_message(m)}")
    sections = [[CHANNEL_HEADING, *channel]] if channel else []
    sections.append([CONVERSATION_HEADING, *conversation])
    return "\n\n".join("\n".join(s) for s in sections)


def _conversation_ids(
    message: discord.Message, chain: list[discord.Message], ordered: list[discord.Message]
) -> set[int]:
    """回覆鏈、發話者的訊息，以及 bot 回覆發話者的訊息。

    bot 的回覆一律用 reply 送出，所以看它回覆的是不是發話者的訊息；bot 回別人的話不算。
    """
    speaker_id, me_id = message.author.id, message.guild.me.id
    ids = {message.id, *(m.id for m in chain)}
    ids |= {m.id for m in ordered if m.author.id == speaker_id}
    for m in ordered:
        ref = m.reference
        if m.author.id == me_id and ref is not None and ref.message_id in ids:
            ids.add(m.id)
    return ids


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
