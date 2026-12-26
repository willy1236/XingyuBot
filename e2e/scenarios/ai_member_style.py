"""AI 相處方式情境：成員在頻道跟 bot 說好稱呼、語氣與梗，之後的回覆照著用；查看、刪除、關閉與 bot 擁有者的修改。

假 Gemini 不看內容：抽取回情境指定的欄位，套用與否一律看主模型收到的 system instruction。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
from sqlalchemy import delete
from sqlmodel import select

from e2e.context import SESSION_COOKIE, Ctx, Failure, wait_until
from e2e.fake_gemini import REPLY, gemini
from e2e.fakes import (
    BOT_ID,
    BOT_OWNER,
    CHANNEL_GENERAL,
    FIRST_USE,
    FRIEND,
    GUILD_ID,
    GUILD_NAME,
    OTHER_CHANNEL,
    OTHER_GUILD_ID,
)
from e2e.scenarios import scenario
from tests.helpers.dashboard_setup import make_session

MEMBER, OTHER = FRIEND, FIRST_USE
NICKNAME = "阿哲大王"
JOKE = "貓是老闆"
KEPT_JOKE = "週五吃拉麵"
OWNER_JOKE = "石頭剪刀布永遠出布"
OWNER_NICKNAME = "阿明"
LATER_NICKNAME = "阿星"
VALUES = (NICKNAME, JOKE, KEPT_JOKE)
FACT = "我養了一隻烏龜叫豆豆"
OWNER_SESSION = "e2e-memory-owner"


class Chat:
    """假 Gemini 的腳本，加上「成員說一句話、等回覆與背景抽取做完」。"""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        #: 下一次抽取要回的 `Extracted` 欄位
        self.next_extraction: dict = {}
        self.extractions: list[str] = []
        self.requests: list[dict] = []
        #: 讓主模型先呼叫這些 tool，拿到結果才回文字
        self.tool_calls: list[dict] = []

    def extract(self, body: dict) -> dict:
        self.extractions.append(json.dumps(body["contents"], ensure_ascii=False))
        fields, self.next_extraction = self.next_extraction, {}
        return fields

    def reply(self, body: dict) -> list[dict]:
        self.requests.append(body)
        answered = any("functionResponse" in part for content in body["contents"] for part in content["parts"])
        if self.tool_calls and not answered:
            return [{"functionCall": call} for call in self.tool_calls]
        return [{"text": REPLY}]

    def say(self, user: int, text: str, *, guild: int = GUILD_ID, channel: int = CHANNEL_GENERAL) -> int:
        from starDiscord.ai_chat import pipeline

        before = len(self.requests)
        message_id = self.ctx.discord.message(guild, channel, user, f"<@{BOT_ID}> {text}")
        self.ctx.discord.run(pipeline.drain_background())
        if len(self.requests) == before:
            raise Failure(f"說「{text}」之後主模型沒有收到請求；Discord 最近的 REST：{self.ctx.discord.requests[-5:]}")
        return message_id

    def instructions(self) -> str:
        """最近一次主模型請求的 system instruction。"""
        return "\n".join(part.get("text", "") for part in self.requests[-1]["systemInstruction"]["parts"])


def _applied(ctx: Ctx, chat: Chat, *, has: tuple[str, ...] = (), lacks: tuple[str, ...] = ()) -> None:
    text = chat.instructions()
    missing = [value for value in has if value not in text]
    extra = [value for value in lacks if value in text]
    if missing or extra:
        raise Failure(f"system instruction 缺 {missing}、多 {extra}：{text[-800:]!r}")


def _leaks(chat: Chat, since: int) -> list[str]:
    """`since` 之後的主模型請求（含 tool 回傳）裡出現了哪些 `MEMBER` 的值。"""
    sent = json.dumps(chat.requests[since:], ensure_ascii=False)
    return [value for value in (*VALUES, FACT) if value in sent]


def _command(ctx: Ctx, user: int, name: str, options: dict | None = None) -> str:
    return ctx.discord.command(GUILD_ID, user, name, options).text


def _choice(ctx: Ctx, user: int, text: str) -> str:
    """`/memory delete` 自動完成裡名稱含 `text` 的那一項的值。"""
    choices = ctx.discord.autocomplete(GUILD_ID, user, "memory delete", "memory")
    matched = [value for name, value in choices if text in name]
    if len(matched) != 1:
        raise Failure(f"自動完成裡含「{text}」的選項應該剛好一個：{choices}")
    return matched[0]


@contextmanager
def _owner_client(ctx: Ctx) -> Iterator[httpx.Client]:
    from starlib.database import DashboardSession

    make_session(ctx.db, user_id=str(BOT_OWNER), session_id=OWNER_SESSION)
    try:
        with httpx.Client(
            base_url=ctx.args.api_url,
            verify=False,
            headers={"Origin": ctx.args.frontend_url},
            cookies={SESSION_COOKIE: OWNER_SESSION},
            timeout=30,
        ) as client:
            yield client
    finally:
        ctx.db.session.rollback()
        if (row := ctx.db.get(DashboardSession, (OWNER_SESSION,))) is not None:
            ctx.db.delete(row)


def _owner_add(ctx: Ctx, owner: httpx.Client, kind: str, text: str, *, expect: int = 200) -> dict:
    response = owner.post(
        f"/dashboard/ops/ai/memories/{MEMBER}/style", json={"guild_id": str(GUILD_ID), "kind": kind, "text": text}
    )
    ctx.expect(response.status_code, expect, f"擁有者新增{kind}的狀態（{response.text[:200]}）")
    return response.json()


@contextmanager
def _ai_enabled(ctx: Ctx, chat: Chat) -> Iterator[None]:
    """兩個伺服器開放 AI、模型指到假 Gemini、放寬每分鐘次數；結束時清掉兩位成員的資料並還原設定。"""
    from starlib.ai_chat import access, model, persona, quota
    from starlib.database import (
        AIKeyUsageDaily,
        AIMemberNotice,
        AIMemberStyle,
        AIMemory,
        AIMemoryPref,
        AIMessageLog,
        AIUsageDaily,
    )

    previous_key = quota.read_key_usage()
    previous_config = quota.read_config()
    enabled = {guild: access.guild_enabled(guild) for guild in (GUILD_ID, OTHER_GUILD_ID)}
    example = persona.PERSONA_PATH.with_name("persona.example.md").read_text(encoding="utf-8")
    try:
        for guild in enabled:
            access.set_guild_enabled(guild, True)
        # 一位成員在這條情境裡一分鐘內會超過預設的 6 次
        quota.set_config(**{**previous_config.__dict__, "per_minute_limit": 1000})
        with ctx.discord.message_scope(), gemini(extract=chat.extract, reply=chat.reply) as (base_url, _):
            env = {
                "GOOGLE_GEMINI_BASE_URL": base_url,
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
                "PYDANTIC_AI_NO_BANNER": "1",
            }
            with (
                patch.dict(os.environ, env),
                patch.object(model, "_models", {}),
                patch.object(persona, "_persona", lambda: example),
            ):
                yield
    finally:
        ctx.db.session.rollback()
        for guild, was in enabled.items():
            access.set_guild_enabled(guild, was)
        quota.set_config(**previous_config.__dict__)
        members = (MEMBER, OTHER)
        ctx.db.session.execute(delete(AIMessageLog).where(AIMessageLog.trigger_author_id.in_(members)))
        for table in (AIMemory, AIMemoryPref, AIMemberStyle, AIMemberNotice, AIUsageDaily):
            ctx.db.session.execute(delete(table).where(table.user_id.in_(members)))
        if (key := ctx.db.get(AIKeyUsageDaily, (previous_key.day,))) is not None:
            if previous_key.calls:
                key.calls = previous_key.calls
            else:
                ctx.db.session.delete(key)
        ctx.db.session.commit()
        quota.load()


@scenario("discord")
def ai_member_style(ctx: Ctx) -> None:
    """成員約好的相處方式只用在本人、本伺服器；看得到、刪得掉、關得掉；bot 擁有者能改，刪掉後能重新約。"""
    from starlib.ai_chat import notices
    from starlib.database import AIMessageLog

    chat = Chat(ctx)
    with _ai_enabled(ctx, chat), _owner_client(ctx) as owner:
        ctx.step("成員在頻道說好稱呼、語氣與梗")
        chat.next_extraction = {"facts": [FACT], "address": NICKNAME, "tone": "teasing", "add_jokes": [JOKE, KEPT_JOKE]}
        first = chat.say(MEMBER, "以後這樣跟我相處\n> 引用別人說的叫我皇上")
        ctx.expect("引用別人說的" in chat.extractions[-1], False, "抽取輸入含引用行")
        log = ctx.db.session.exec(select(AIMessageLog).where(AIMessageLog.trigger_message_id == first)).one_or_none()
        if log is None:
            raise Failure("第一次對話沒有紀錄")
        reply = ctx.discord.message_snapshot(log.reply_message_id)["content"]
        ctx.expect(notices.TEXTS["memory_hint"] in reply, True, f"第一次記下時回覆補上記憶提示：{reply!r}")

        ctx.step("下一次對話照著用")
        chat.say(MEMBER, "早安")
        _applied(ctx, chat, has=(*VALUES, FACT, "嗆"))
        # SDK 原樣送出 snake_case 的欄位名，Google 的 JSON 解析兩種都收
        thinking = chat.requests[-1]["generationConfig"].get("thinkingConfig", {})
        ctx.expect(thinking.get("thinking_level"), "MEDIUM", "主回覆的思考等級")

        ctx.step("另一位成員問起，拿不到")
        chat.tool_calls = [{"name": "recall_my_memories", "args": {}}]
        since = len(chat.requests)
        chat.say(OTHER, f"<@{MEMBER}> 喜歡人家怎麼叫他？")
        ctx.expect(len(chat.requests) - since, 2, "主模型呼叫 tool 後再回覆的請求數")
        ctx.expect(_leaks(chat, since), [], "另一位成員的請求含有本人的相處方式或事實")

        ctx.step("本人在另一個伺服器，問起拿得到事實，相處方式不套用")
        since = len(chat.requests)
        chat.say(MEMBER, "你都怎麼叫我？", guild=OTHER_GUILD_ID, channel=OTHER_CHANNEL)
        ctx.expect(len(chat.requests) - since, 2, "主模型呼叫 tool 後再回覆的請求數")
        ctx.expect(_leaks(chat, since), [FACT], "另一個伺服器的請求只該有本人的事實")
        chat.tool_calls = []

        ctx.step("/memory view 只有本人看得到，別人刪不掉")
        mine = _command(ctx, MEMBER, "memory view")
        for expected in (*VALUES, "嗆", GUILD_NAME):
            ctx.expect(expected in mine, True, f"本人的 /memory view 含 {expected}：{mine!r}")
        theirs = _command(ctx, OTHER, "memory view")
        ctx.expect([value for value in VALUES if value in theirs], [], "別人的 /memory view 含本人的相處方式")
        refused = _command(ctx, OTHER, "memory delete", {"memory": _choice(ctx, MEMBER, JOKE)})
        ctx.expect("找不到這條記憶" in refused, True, f"別人用本人的選項值刪除：{refused!r}")

        ctx.step("/memory off：不套用、不抽取、後台寫不進去，但仍看得到")
        _command(ctx, MEMBER, "memory off")
        extracted = len(chat.extractions)
        chat.say(MEMBER, "叫我別的")
        _applied(ctx, chat, lacks=VALUES)
        ctx.expect(len(chat.extractions), extracted, "關閉記憶時的抽取次數")
        ctx.expect(_owner_add(ctx, owner, "tone", "溫柔", expect=409)["error"], "memory_disabled", "後台寫入的錯誤碼")
        ctx.expect(NICKNAME in _command(ctx, MEMBER, "memory view"), True, "關閉時 /memory view 仍列出")
        _command(ctx, MEMBER, "memory on")
        chat.say(MEMBER, "我回來了")
        _applied(ctx, chat, has=(*VALUES, "嗆"))

        ctx.step("bot 擁有者新增梗、改稱呼")
        _owner_add(ctx, owner, "joke", OWNER_JOKE)
        _owner_add(ctx, owner, "address", OWNER_NICKNAME)
        chat.say(MEMBER, "哈囉")
        _applied(ctx, chat, has=(OWNER_NICKNAME, OWNER_JOKE, JOKE), lacks=(NICKNAME,))
        lines = _command(ctx, MEMBER, "memory view").splitlines()
        marked = {value: any("bot 擁有者" in line for line in lines if value in line) for value in (OWNER_JOKE, JOKE)}
        ctx.expect(marked, {OWNER_JOKE: True, JOKE: False}, "/memory view 標示 bot 擁有者設定的項目")

        ctx.step("成員刪掉一條梗")
        deleted = _command(ctx, MEMBER, "memory delete", {"memory": _choice(ctx, MEMBER, JOKE)})
        ctx.expect("已刪除" in deleted, True, f"刪除單一項的回覆：{deleted!r}")
        chat.say(MEMBER, "在嗎")
        _applied(ctx, chat, has=(OWNER_NICKNAME, KEPT_JOKE, OWNER_JOKE), lacks=(JOKE,))

        ctx.step("/memory clear 按確認後什麼都不套用")
        ask = ctx.discord.command(GUILD_ID, MEMBER, "memory clear")
        buttons = {b["label"]: b["custom_id"] for row in ask.raw["data"]["components"] for b in row["components"]}
        mark = len(ctx.discord.requests)
        ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, MEMBER, ask.message_id, buttons["全部刪除"])
        wait_until(
            lambda: any(
                str((call.body or {}).get("content", "")).startswith("已刪除") for call in ctx.discord.requests[mark:]
            ),
            "全部刪除的回覆",
        )
        chat.say(MEMBER, "還記得嗎")
        _applied(ctx, chat, lacks=(OWNER_NICKNAME, KEPT_JOKE, OWNER_JOKE))

        ctx.step("刪除之後重新約，照樣生效")
        chat.next_extraction = {"address": LATER_NICKNAME}
        chat.say(MEMBER, "重新叫我")
        chat.say(MEMBER, "嗨")
        _applied(ctx, chat, has=(LATER_NICKNAME,))
