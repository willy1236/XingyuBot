"""A-01 擁有者設定與空的主伺服器：OWNER_IDS 的三個判斷面，以及 HAPPYCAMP_GUILD 為空時 bot 照常運作。"""

from __future__ import annotations

import httpx
from discord import AuditLogAction

from e2e.context import Ctx, Failure
from e2e.fakes import (
    CHANNEL_GENERAL,
    FRIEND,
    GUILD_ID,
    OTHER_GUILD_ID,
    OTHER_MEMBER,
    OWNER_MEMBER_1,
    OWNER_MEMBER_2,
)
from e2e.scenarios import scenario
from tests.helpers.dashboard_setup import make_session

NOT_OWNER = "你不是機器人擁有者"
NOT_CREATOR = "你不是此投票的發起人"
NO_MAIN_GUILD = "未設定主伺服器"


@scenario("discord")
def owner_ids_command_check(ctx: Ctx) -> None:
    """OWNER_IDS 兩個帳號都能執行 `@commands.is_owner()` 的指令，第三個帳號（有管理員權限）被拒。"""
    for who, uid in (("第一位擁有者", OWNER_MEMBER_1), ("第二位擁有者", OWNER_MEMBER_2)):
        ctx.step(f"{who}執行 /help_owner")
        reply = ctx.discord.command(OTHER_GUILD_ID, uid, "help_owner")
        if NOT_OWNER in reply.text or not reply.embeds:
            raise Failure(f"{who}不應被拒絕：{reply.text!r}")
    ctx.step("不在 OWNER_IDS 的帳號執行 /help_owner")
    reply = ctx.discord.command(OTHER_GUILD_ID, OTHER_MEMBER, "help_owner")
    if NOT_OWNER not in reply.text:
        raise Failure(f"第三個帳號應被拒絕並回「{NOT_OWNER}」：{reply.text!r}")


@scenario("api")
def owner_ids_dashboard_check(ctx: Ctx) -> None:
    """後台 /dashboard/me 的 is_bot_owner：兩個擁有者為真，第三個帳號為假。"""
    from e2e.context import SESSION_COOKIE

    cases = {OWNER_MEMBER_1: True, OWNER_MEMBER_2: True, OTHER_MEMBER: False}
    sids = {uid: f"e2e-owner-{uid}" for uid in cases}
    try:
        for uid, sid in sids.items():
            make_session(ctx.db, user_id=str(uid), session_id=sid)
        for uid, expected in cases.items():
            ctx.step(f"帳號 {uid} 讀取 /dashboard/me")
            # 另開請求：ctx.http 的 cookie jar 會記住每次帶的 cookie，不能拿來切換身分
            me = httpx.get(
                f"{ctx.args.api_url}/dashboard/me",
                cookies={SESSION_COOKIE: sids[uid]},
                headers={"Origin": ctx.args.frontend_url},
                verify=False,
                timeout=30,
            )
            ctx.expect(me.status_code, 200, f"帳號 {uid} 讀取 /dashboard/me 的狀態")
            ctx.expect(me.json()["is_bot_owner"], expected, f"帳號 {uid} 的 is_bot_owner")
    finally:
        ctx.db.session.rollback()
        from starlib.database import DashboardSession

        for sid in sids.values():
            if (row := ctx.db.get(DashboardSession, (sid,))) is not None:
                ctx.db.delete(row)


@scenario("discord")
def owner_ids_poll_result_check(ctx: Ctx) -> None:
    """投票結果：非發起人的擁有者兩人都能看，第三個帳號被擋。"""
    owned = None
    with ctx.discord.message_scope():
        try:
            ctx.step("以後台 session 使用者建立投票")
            created = ctx.api(
                "POST",
                f"/dashboard/guilds/{GUILD_ID}/polls",
                json={"title": "E2E 擁有者投票", "options": ["甲", "乙"], "channel_id": str(CHANNEL_GENERAL)},
            )
            owned = created["poll_id"]
            for who, uid in (("第一位擁有者", OWNER_MEMBER_1), ("第二位擁有者", OWNER_MEMBER_2)):
                ctx.step(f"{who}查看非自己發起的投票結果")
                reply = ctx.discord.command(OTHER_GUILD_ID, uid, "poll result", {"投票id": owned})
                if NOT_CREATOR in reply.text:
                    raise Failure(f"{who}不應被拒絕：{reply.text!r}")
            ctx.step("不在 OWNER_IDS 的非發起人查看投票結果")
            reply = ctx.discord.command(OTHER_GUILD_ID, OTHER_MEMBER, "poll result", {"投票id": owned})
            if NOT_CREATOR not in reply.text:
                raise Failure(f"第三個帳號應被拒絕並回「{NOT_CREATOR}」：{reply.text!r}")
        finally:
            ctx.db.session.rollback()
            if owned is not None:
                ctx.db.delete_poll(owned)


@scenario(
    "discord",
    env={"HAPPYCAMP_GUILD": "[]", "DEBUG_MODE": "false", "DEBUG_GUILDS": f"[{OTHER_GUILD_ID}]"},
)
def no_main_guild(ctx: Ctx) -> None:
    """HAPPYCAMP_GUILD 為空：一般訊息、成員加入、審核紀錄都不出錯，/findmember 回「未設定主伺服器」。"""
    discord = ctx.discord
    ctx.step("bot 在空的主伺服器設定下完成啟動")
    ctx.expect(discord.listener_errors, [], "啟動期間事件監聽器的錯誤")

    ctx.step("一般伺服器訊息")
    discord.message(GUILD_ID, CHANNEL_GENERAL, FRIEND, "大家好")
    ctx.step("成員加入")
    discord.member_join(GUILD_ID, 9100000000000601)
    ctx.step("審核紀錄（成員更新）")
    discord.audit_log_entry(GUILD_ID, AuditLogAction.member_update.value, FRIEND, FRIEND)
    ctx.step("確認事件監聽器沒有拋出例外")
    ctx.expect(discord.listener_errors, [], "三種事件之後事件監聽器的錯誤（不應有 IndexError）")

    ctx.step("擁有者叫用 /findmember")
    reply = discord.command(OTHER_GUILD_ID, OWNER_MEMBER_1, "findmember", {"伺服器id": str(GUILD_ID)})
    if NO_MAIN_GUILD not in reply.text:
        raise Failure(f"/findmember 應回「{NO_MAIN_GUILD}」：{reply.text!r}")
