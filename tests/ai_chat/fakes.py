"""AI 對話測試用的假 Discord 物件與模型替身。

Discord 物件用 `MagicMock(spec=...)` 組，`isinstance` 判斷與 async 方法都和真物件一致；
其餘屬性在這裡明確給值，未給的屬性存取時回 MagicMock。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from starDiscord.bot import DiscordBot

BOT_ID = 9190000000000011
_ids = itertools.count(9190000000000012)
_guild_ids = itertools.count(9190000000000013)
_t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_clock = itertools.count()


def next_id() -> int:
    return next(_ids)


def next_guild_id() -> int:
    """每個測試用不同的伺服器 ID，避免以伺服器為單位的快取互相影響。"""
    return next(_guild_ids)


def _next_time() -> datetime:
    return _t0 + timedelta(seconds=next(_clock))


def make_bot() -> MagicMock:
    bot = MagicMock(spec=DiscordBot)
    user = MagicMock(spec=discord.ClientUser)
    user.id = BOT_ID
    user.bot = True
    user.name = "xingyu"
    user.display_name = "星羽"
    user.global_name = "星羽"
    user.mention = f"<@{BOT_ID}>"
    user.mentioned_in = lambda m: bool(m.mention_everyone) or any(u.id == BOT_ID for u in m.mentions)
    bot.user = user
    bot.is_owner = AsyncMock(return_value=False)
    bot.about_embed = MagicMock(return_value=discord.Embed(title="about"))
    bot.debug_mode = False
    return bot


def make_owner(bot: MagicMock, member) -> None:
    """讓 `bot.is_owner` 只對這位成員回 True。"""
    bot.is_owner = AsyncMock(side_effect=lambda user: user.id == member.id)


def make_member(guild, *, name: str = "小明", bot: bool = False, user_id: int | None = None) -> MagicMock:
    m = MagicMock(spec=discord.Member)
    m.id = user_id or next_id()
    m.bot = bot
    m.name = name
    m.display_name = name
    m.global_name = name
    m.mention = f"<@{m.id}>"
    m.guild = guild
    m.get_role = MagicMock(return_value=None)
    m.roles = []
    return m


def make_guild(bot, guild_id: int | None = None) -> MagicMock:
    g = MagicMock(spec=discord.Guild)
    g.id = guild_id or next_guild_id()
    g.name = "測試伺服器"
    me = make_member(g, name="星羽", bot=True, user_id=BOT_ID)
    g.me = me
    g._channels = {}
    g.get_channel = lambda cid: g._channels.get(cid)
    g.get_channel_or_thread = g.get_channel
    g.get_thread = g.get_channel
    g.get_member = lambda uid: me if uid == BOT_ID else None
    bot.get_guild = MagicMock(side_effect=lambda gid: g if gid == g.id else None)
    return g


class FakeHistory:
    """`channel.history(...)` 的替身，依 `before` 回傳較舊的訊息，新到舊，支援 `async for` 與 `flatten()`。"""

    def __init__(self, channel):
        self.channel = channel

    def __call__(self, limit=100, before=None, after=None, around=None, oldest_first=None):
        msgs = list(self.channel._messages.values())
        if before is not None:
            cutoff = before if isinstance(before, datetime) else getattr(before, "created_at", None)
            if cutoff is None:
                msgs = [m for m in msgs if m.id < before.id]
            else:
                msgs = [m for m in msgs if m.created_at < cutoff]
        msgs.sort(key=lambda m: m.created_at, reverse=not oldest_first)
        if limit is not None:
            msgs = msgs[:limit]
        return _AsyncList(msgs)


class _AsyncList:
    def __init__(self, items):
        self._items = items

    def __aiter__(self):
        async def gen():
            for item in self._items:
                yield item

        return gen()

    async def flatten(self):
        return list(self._items)


def make_channel(guild, *, name: str = "general", send_messages: bool = True) -> MagicMock:
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = next_id()
    ch.name = name
    ch.guild = guild
    ch.type = discord.ChannelType.text
    ch.mention = f"<#{ch.id}>"
    perms = discord.Permissions.all()
    perms.send_messages = send_messages
    perms.send_messages_in_threads = send_messages
    ch.permissions_for = MagicMock(return_value=perms)
    ch._messages = {}
    ch._deleted = set()
    ch.history = FakeHistory(ch)

    async def fetch_message(mid):
        if mid in ch._deleted or mid not in ch._messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
        return ch._messages[mid]

    ch.fetch_message = AsyncMock(side_effect=fetch_message)
    ch.send = AsyncMock(side_effect=lambda *a, **k: _sent_message(ch))
    guild._channels[ch.id] = ch
    return ch


def make_thread(parent) -> MagicMock:
    th = MagicMock(spec=discord.Thread)
    th.id = next_id()
    th.name = "討論串"
    th.guild = parent.guild
    th.parent = parent
    th.parent_id = parent.id
    th.type = discord.ChannelType.public_thread
    th.mention = f"<#{th.id}>"
    th.permissions_for = parent.permissions_for
    th._messages = {}
    th._deleted = set()
    th.history = FakeHistory(th)
    th.fetch_message = AsyncMock(side_effect=lambda mid: th._messages[mid])
    th.send = AsyncMock(side_effect=lambda *a, **k: _sent_message(th))
    parent.guild._channels[th.id] = th
    return th


def _sent_message(channel) -> MagicMock:
    m = MagicMock(spec=discord.Message)
    m.id = next_id()
    m.channel = channel
    m.guild = channel.guild
    m.created_at = _next_time()
    return m


def make_reference(target, *, resolved: bool = True) -> MagicMock:
    ref = MagicMock(spec=discord.MessageReference)
    ref.message_id = target.id
    ref.channel_id = target.channel.id
    ref.guild_id = target.guild.id
    ref.resolved = target if resolved else None
    ref.cached_message = target if resolved else None
    ref.fail_if_not_exists = True
    return ref


def make_message(
    channel,
    author,
    content: str,
    *,
    mentions: Iterable = (),
    reply_to=None,
    resolved: bool = True,
    webhook_id: int | None = None,
    embeds: list[discord.Embed] | None = None,
) -> MagicMock:
    msg = MagicMock(spec=discord.Message)
    msg.id = next_id()
    msg.channel = channel
    msg.guild = channel.guild
    msg.author = author
    msg.content = content
    msg.clean_content = content
    msg.system_content = content
    msg.embeds = embeds or []
    msg.attachments = []
    msg.stickers = []
    msg.mentions = list(mentions)
    msg.raw_mentions = [u.id for u in msg.mentions]
    msg.role_mentions = []
    msg.mention_everyone = False
    msg.webhook_id = webhook_id
    msg.created_at = _next_time()
    msg.edited_at = None
    msg.reference = make_reference(reply_to, resolved=resolved) if reply_to is not None else None
    msg.type = discord.MessageType.reply if reply_to is not None else discord.MessageType.default
    msg.jump_url = f"https://discord.com/channels/{channel.guild.id}/{channel.id}/{msg.id}"
    msg.reply = AsyncMock(side_effect=lambda *a, **k: _sent_message(channel))
    msg.add_reaction = AsyncMock()
    channel._messages[msg.id] = msg
    return msg


# ── 模型替身 ──────────────────────────────────────────────


class ModelSpy:
    """包 FunctionModel：記錄每次呼叫看到的訊息與 instructions，回固定文字或丟指定例外。"""

    def __init__(self, reply: str = "你好呀，我是星羽。", error: BaseException | None = None):
        self.reply = reply
        self.error = error
        self.calls: list[tuple[list, AgentInfo]] = []
        self.model = FunctionModel(self._fn)

    def _fn(self, messages, info: AgentInfo) -> ModelResponse:
        self.calls.append((messages, info))
        if self.error is not None:
            raise self.error
        return ModelResponse(parts=[TextPart(self.reply)])

    def seen_text(self, call: int = 0) -> str:
        """該次呼叫送給模型的所有文字：system prompt、instructions、使用者訊息。"""
        messages, info = self.calls[call]
        texts = [getattr(info, "instructions", None) or ""]
        for message in messages:
            for part in getattr(message, "parts", []):
                content = getattr(part, "content", None)
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    texts.extend(c for c in content if isinstance(c, str))
        return "\n".join(texts)


# ── seam 替換 ────────────────────────────────────────────

_CONSUMERS = (
    "starDiscord.ai_chat.pipeline",
    "starDiscord.ai_chat.agent",
    "starDiscord.ai_chat.context",
    "starDiscord.ai_chat.safety",
    "starDiscord.ai_chat.lifecycle",
    "starDiscord.cmds.ai_chat",
    "starlib.ai_chat.model",
)


def patch_seam(monkeypatch, module, name: str, value) -> None:
    """替換卡上定義的接縫函式：模組本身，以及用 `from ... import name` 綁進來的使用端。"""
    original = getattr(module, name)
    monkeypatch.setattr(module, name, value)
    for modname in _CONSUMERS:
        consumer = sys.modules.get(modname)
        if consumer is not None and consumer is not module and getattr(consumer, name, None) is original:
            monkeypatch.setattr(consumer, name, value)


def patch_seam_anywhere(monkeypatch, name: str, value, modules: Iterable[str]) -> None:
    """接縫所在模組卡上沒寫死時，替換列出的模組中所有定義了這個名稱的地方；一個都沒有就失敗。"""
    patched = False
    for modname in modules:
        mod = sys.modules.get(modname)
        if mod is not None and hasattr(mod, name):
            monkeypatch.setattr(mod, name, value)
            patched = True
    assert patched, f"{name} 不在 {list(modules)} 任何一個模組裡"


def sent_calls(*mocks) -> list:
    """所有送出訊息的呼叫（message.reply、channel.send）。"""
    return [c for m in mocks for c in m.await_args_list]


def call_text(call) -> str | None:
    if call.args:
        return call.args[0]
    return call.kwargs.get("content")


def none_mentions_dict() -> dict:
    return discord.AllowedMentions.none().to_dict()


# ── A-07：按鈕互動與 embed ────────────────────────────────


def make_interaction(user, message) -> MagicMock:
    """按鈕互動的替身：`response.send_message`／`response.edit_message`／`followup.send` 都是 AsyncMock。"""
    it = MagicMock(spec=discord.Interaction)
    it.user = user
    it.message = message
    it.guild = getattr(message, "guild", None)
    response = MagicMock()
    response.send_message = AsyncMock()
    response.edit_message = AsyncMock()
    response.defer = AsyncMock()
    response.is_done = MagicMock(return_value=False)
    it.response = response
    it.followup = MagicMock()
    it.followup.send = AsyncMock()
    it.edit_original_response = AsyncMock()
    return it


def embed_text(embed) -> str:
    """embed 裡所有看得到的文字：標題、說明、欄位、footer、author。"""
    if embed is None:
        return ""
    parts = [embed.title, embed.description]
    for f in embed.fields:
        parts.extend([f.name, f.value])
    footer = getattr(embed, "footer", None)
    parts.append(getattr(footer, "text", None))
    author = getattr(embed, "author", None)
    parts.append(getattr(author, "name", None))
    return "\n".join(p for p in parts if isinstance(p, str))


def call_rendered_text(call) -> str:
    """一次送出／編輯呼叫的內容加上 embed(s) 的文字。"""
    parts = [call_text(call) or ""]
    if call.kwargs.get("embed") is not None:
        parts.append(embed_text(call.kwargs["embed"]))
    for e in call.kwargs.get("embeds") or []:
        parts.append(embed_text(e))
    return "\n".join(parts)


def delete_rows_if_table(engine, table: str, where: str, params: dict) -> None:
    """測試結束清資料；表還不存在（功能未實作）時略過，讓失敗只出現在測試本體。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        if conn.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar() is None:
            return
        conn.execute(text(f"DELETE FROM {table} WHERE {where}"), params)  # noqa: S608  表名與條件由測試寫死


# ── A-24～A-26：相處方式 ──────────────────────────────────


def extraction_model(**fields) -> FunctionModel:
    """抽取 agent 的模型替身：以 `extraction.Extracted` 的欄位作為輸出，沒給的欄位用預設值。"""
    return FunctionModel(lambda messages, info: ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, fields)]))


def remember(user_id: int, guild_id: int, *, said_at: datetime | None = None, said: str = "跟你約好", **fields) -> bool:
    """經 `extraction.extract` 存下事實或相處方式；`said_at` 省略時是現在。回傳 `extract` 的回傳值。"""
    from starlib.ai_chat import extraction
    from starlib.utils import nowtz

    with extraction.extract_agent.override(model=extraction_model(**fields)):
        return asyncio.run(extraction.extract(user_id, guild_id, said, None, said_at=said_at or nowtz()))


def style_of(user_id: int, guild_id: int) -> str | None:
    """prompt 裡的相處方式段落，讀完釋放 session。"""
    from starlib import sqldb
    from starlib.ai_chat import memory, prompt

    try:
        return prompt.style_section(memory.read(user_id, guild_id, memory.Use.REPLY).style)
    finally:
        sqldb.release_session()


def quoted(value: str) -> str:
    """相處方式裡成員的字在 prompt 中的寫法。"""
    return json.dumps(value, ensure_ascii=False)
