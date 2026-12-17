"""Discord 指令情境：從假 gateway 送斜線指令給真的 DiscordBot，驗資料庫與 bot 的回覆。"""

from __future__ import annotations

import os
from datetime import timedelta
from threading import Event
from time import monotonic
from unittest.mock import patch

from sqlalchemy import delete
from sqlmodel import select

from e2e.context import Ctx, Failure
from e2e.fake_discord import UserOption
from e2e.fake_gemini import FACT, REPLY, gemini
from e2e.fakes import (
    BOT_ID,
    CHANNEL_GENERAL,
    FIRST_USE,
    FRIEND,
    GUILD_ID,
    ROLE_MEMBER,
    ROLE_TICKET_MANAGER,
    SINGLE_PERMISSION_MEMBERS,
    TICKET_CATEGORY,
    TICKET_MANAGER,
    USER,
)
from e2e.scenarios import scenario
from starlib.database import GuildSetting, TicketChannel, TicketLobbyManagerRole, UserPoll, WarningType

GUILD = f"/dashboard/guilds/{GUILD_ID}"


def _contains(ctx: Ctx, text: str, expected: str, what: str) -> None:
    if expected not in text:
        raise Failure(f"{what}：預期包含 {expected!r}，實際 {text!r}")


def _buttons(ctx: Ctx, message_id: int) -> dict[str, str]:
    message = ctx.discord.message_snapshot(message_id)
    return {button["label"]: button["custom_id"] for row in message["components"] for button in row["components"]}


def _until(check, what: str, timeout: float = 5):
    deadline = monotonic() + timeout
    waiter = Event()
    while not (result := check()):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Failure(f"{what}：{timeout} 秒內未發生")
        waiter.wait(min(remaining, 0.05))
    return result


def _voice_counter(ctx: Ctx) -> bool | None:
    """資料庫目前的語音時數統計；沒有設定列回 None。每次都向資料庫重讀。"""
    row = ctx.db.get_guild_setting_fresh(GUILD_ID)
    return None if row is None else bool(row.voice_time_counter)


@scenario("discord")
def server_setting(ctx: Ctx) -> None:
    """/server setting：有 Manage Guild 的成員開關設定會寫入資料庫並回覆；沒有的成員被擋下且資料庫不變。"""
    only_guild = SINGLE_PERMISSION_MEMBERS["guild"][0]
    only_channels = SINGLE_PERMISSION_MEMBERS["channels"][0]
    setting = "server setting"
    try:
        ctx.step("管理員開啟語音時數統計")
        reply = ctx.discord.command(GUILD_ID, USER, setting, {"語音時數統計": True})
        if "伺服器設定已更新" not in reply.text:
            raise Failure(f"管理員開啟設定的回覆不是「伺服器設定已更新」：{reply.text!r}")
        ctx.expect(_voice_counter(ctx), True, "開啟後資料庫的語音時數統計")

        ctx.step("只有 Manage Guild 的成員關閉語音時數統計")
        reply = ctx.discord.command(GUILD_ID, only_guild, setting, {"語音時數統計": False})
        if "伺服器設定已更新" not in reply.text:
            raise Failure(f"只有 Manage Guild 的成員關閉設定的回覆不是「伺服器設定已更新」：{reply.text!r}")
        ctx.expect(_voice_counter(ctx), False, "關閉後資料庫的語音時數統計")

        ctx.step("沒有 Manage Guild 的成員（無權限、只有 Manage Channels）嘗試開啟")
        for who, uid in (("沒有任何權限", FRIEND), ("只有 Manage Channels", only_channels)):
            reply = ctx.discord.command(GUILD_ID, uid, setting, {"語音時數統計": True})
            if "伺服器設定已更新" in reply.text:
                raise Failure(f"{who}的成員竟然改得動設定：{reply.text!r}")
            ctx.expect(_voice_counter(ctx), False, f"{who}的成員嘗試後資料庫的語音時數統計")
    finally:
        ctx.db.session.rollback()
        row = ctx.db.get(GuildSetting, (GUILD_ID,))
        if row is not None:
            ctx.db.delete(row)


@scenario("discord")
def first_identity_command(ctx: Ctx) -> None:
    title = "E2E 第一次建立歌單"
    ctx.expect(ctx.db.get_discord_identity(FIRST_USE), None, "指令前沒有身分對應")
    with ctx.discord.message_scope():
        try:
            ctx.step("沒有析域帳號的成員首次用 Discord 指令建立歌單")
            reply = ctx.discord.command(GUILD_ID, FIRST_USE, "playlist create", {"歌單": title})
            _contains(ctx, reply.text, f"已建立歌單「{title}」", "首次身分指令回覆")
            ctx.expect(reply.ephemeral, True, "歌單建立回覆只給操作者")
            identity = ctx.db.get_discord_identity(FIRST_USE)
            ctx.expect(identity.is_formal if identity else None, False, "第一次指令寫入臨時身分")
            playlist = ctx.db.get_music_playlist(identity.user_id, title)
            ctx.expect(playlist.user_id if playlist else None, identity.user_id, "歌單歸屬於新建立的臨時身分")
        finally:
            ctx.db.session.rollback()
            if (identity := ctx.db.get_discord_identity(FIRST_USE)) is not None:
                if (playlist := ctx.db.get_music_playlist(identity.user_id, title)) is not None:
                    ctx.db.delete_music_playlist(playlist.id)
                ctx.db.delete(identity)


@scenario("discord")
def poll_buttons_restart(ctx: Ctx) -> None:
    with ctx.discord.message_scope():
        ctx.step("建立有兩種選項的投票並從 Discord 按鈕投票")
        created = ctx.api(
            "POST",
            f"{GUILD}/polls",
            json={"title": "E2E 投票按鈕", "options": ["甲", "乙"], "channel_id": str(CHANNEL_GENERAL)},
        )
        pid = created["poll_id"]
        mid = int(created["message_url"].rsplit("/", 1)[-1])
        buttons = _buttons(ctx, mid)
        query = select(UserPoll.vote_option).where(UserPoll.poll_id == pid, UserPoll.discord_id == FRIEND)

        def press(label: str, expected: str) -> None:
            reply = ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, FRIEND, mid, buttons[label])
            _contains(ctx, reply.text, expected, f"投票按鈕 {label} 的回覆")
            ctx.expect(reply.ephemeral, True, "投票按鈕回覆只給投票者")

        try:
            press("甲", "已投票給 甲")
            ctx.step("達到票數上限被拒絕，取消後可改投")
            press("乙", "已投了 1 票而無法投票")
            press("取消投票", "已取消投票")
            press("乙", "已投票給 乙")
            press("乙", "已取消投票給 乙")
            ctx.expect(ctx.db.session.exec(query).all(), [], "重複按同一選項會取消該票")

            ctx.step("重啟真 DiscordBot，舊訊息的投票按鈕仍可使用")
            previous = ctx.discord.bot
            ctx.expect(ctx.discord.restart() is previous, False, "重啟後是新的 DiscordBot")
            press("乙", "已投票給 乙")
            option_id = int(buttons["乙"].rsplit("_", 1)[-1])
            ctx.expect(ctx.db.session.exec(query).all(), [option_id], "重啟後只記一張乙選項的票")
        finally:
            ctx.db.session.rollback()
            ctx.db.delete_poll(pid)


@scenario("discord")
def reaction_role_buttons(ctx: Ctx) -> None:
    with ctx.discord.message_scope():
        ctx.step("建立身分組訊息，普通成員按下按鈕取得再移除身分組")
        created = ctx.api(
            "POST",
            f"{GUILD}/reaction-roles",
            json={
                "target": {"kind": "new", "channel_id": str(CHANNEL_GENERAL)},
                "message": {"content": "按鈕可調整成員身分組"},
                "buttons": [{"role_id": str(ROLE_MEMBER), "title": "成員"}],
            },
        )
        mid = int(created["message_id"])
        path = f"/guilds/{GUILD_ID}/members/{FRIEND}/roles/{ROLE_MEMBER}"
        mark = len(ctx.discord.requests)
        try:
            button = _buttons(ctx, mid)["成員"]
            for expected in ("已給予 成員 身分組", "已移除 成員 身分組"):
                reply = ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, FRIEND, mid, button)
                _contains(ctx, reply.text, expected, "身分組按鈕回覆")
                ctx.expect(reply.ephemeral, True, "身分組回覆只給操作者")
            calls = [call.method for call in ctx.discord.requests[mark:] if call.path == path]
            ctx.expect(calls, ["PUT", "DELETE"], "Discord 收到先給予再移除身分組")
        finally:
            ctx.discord.clear_member_role(GUILD_ID, FRIEND, ROLE_MEMBER)
            ctx.db.delete_reaction_role_message(mid)


@scenario("discord")
def moderation_commands(ctx: Ctx) -> None:
    actor = USER
    reason = "E2E 指令處置原因"
    specs = (
        ("warning add", WarningType.Warning, "已被警告", {}, None),
        ("timeout", WarningType.Timeout, "已被禁言", {"時長": "2m"}, "PATCH"),
        ("ban", WarningType.Ban, "（停權）", {}, "PUT"),
    )
    with ctx.discord.message_scope():
        try:
            for command, kind, title, options, method in specs:
                ctx.step(f"/{command} 由 Discord 送出並確認公告與紀錄")
                mark = len(ctx.discord.requests)
                reply = ctx.discord.command(
                    GUILD_ID, actor, command, {"用戶": UserOption(FRIEND), "原因": reason, **options}
                )
                _contains(ctx, reply.text, title, f"/{command} 的公告")
                ctx.expect(reply.ephemeral, False, f"/{command} 公開公告")
                ctx.expect(reply.content, f"<@{FRIEND}>", f"/{command} 公告的處置對象")
                matches = [
                    row
                    for row in ctx.db.get_warnings(FRIEND, GUILD_ID)
                    if row.reason == reason and row.moderate_type == kind
                ]
                ctx.expect(
                    [(row.moderate_user, row.guild_only) for row in matches],
                    [(actor, True)],
                    f"/{command} 寫入伺服器警告紀錄",
                )
                if kind is WarningType.Timeout:
                    ctx.expect(matches[0].last_time, timedelta(minutes=2), "禁言寫入解析後的時長")
                    path = f"/guilds/{GUILD_ID}/members/{FRIEND}"
                else:
                    path = f"/guilds/{GUILD_ID}/bans/{FRIEND}"
                calls = [
                    call.method for call in ctx.discord.requests[mark:] if call.path == path and call.method != "GET"
                ]
                ctx.expect(calls, [method] if method else [], f"/{command} 呼叫 Discord 的方法")
        finally:
            for row in ctx.db.get_warnings(FRIEND, GUILD_ID):
                if row.reason == reason:
                    ctx.db.remove_warning(row.warning_id)


@scenario("discord")
def missing_optional_credentials(ctx: Ctx) -> None:
    ctx.step("缺氣象及 LINE 憑證時，DiscordBot 與其他排程照常啟動")
    bot = ctx.discord.restart(register_jobs=True)
    jobs = _until(lambda: {job.id for job in bot.scheduler.get_jobs()}, "非氣象排程登記")
    ctx.expect("apex_map_rotation" in jobs, True, "缺氣象憑證仍登記其他功能的排程")
    weather_jobs = {"forecast_update", "weather_check", "earthquake_check", "weather_warning_check"}
    ctx.expect(sorted(jobs & weather_jobs), [], "缺氣象憑證時不登記氣象排程")

    ctx.step("氣象指令與 LINE webhook 明確回報缺少憑證")
    with ctx.discord.message_scope():
        reply = ctx.discord.command(GUILD_ID, FRIEND, "earthquake")
        _contains(ctx, reply.text, "此功能未設定", "缺氣象憑證的指令回覆")
        ctx.expect(reply.ephemeral, True, "缺憑證回覆只給操作者")
    response = ctx.api("POST", "/callback/linebot", expect=503, content="{}", headers={"X-Line-Signature": "fake"})
    ctx.expect(response, {"error": "feature_not_configured"}, "缺 LINE 憑證的 webhook 回應")
    ctx.expect(ctx.api("GET", "/dashboard/me")["id"], str(USER), "缺可選憑證時後台仍可用")


@scenario("discord")
def ticket_buttons(ctx: Ctx) -> None:
    with ctx.discord.message_scope():
        try:
            ctx.step("普通成員從開單按鈕建立一個私人頻道")
            lobby = ctx.api(
                "POST",
                f"{GUILD}/tickets/lobbies",
                json={
                    "lobby_channel": {"kind": "existing", "id": str(CHANNEL_GENERAL)},
                    "ticket_category_id": str(TICKET_CATEGORY),
                    "manager_role_ids": [str(ROLE_TICKET_MANAGER)],
                    "name_prefix": "support",
                    "one_per_user": True,
                    "message": {"content": "按下按鈕開單"},
                    "button_label": "開單",
                },
            )
            mid = int(lobby["message_id"])
            button = _buttons(ctx, mid)["開單"]
            mark = len(ctx.discord.requests)
            opened = ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, FRIEND, mid, button)
            _contains(ctx, opened.text, "已建立私人頻道", "開單者收到頻道連結")
            ctx.expect(opened.ephemeral, True, "開單回覆只給開單者")
            cid = ctx.db.find_user_ticket(CHANNEL_GENERAL, FRIEND)
            ctx.expect(cid is not None, True, "開單後資料庫有私人頻道")
            _contains(ctx, opened.text, f"<#{cid}>", "開單回覆含資料庫中的頻道")
            [create] = [
                c
                for c in ctx.discord.requests[mark:]
                if c.method == "POST" and c.path == f"/guilds/{GUILD_ID}/channels"
            ]
            overwrites = {int(o["id"]): o for o in create.body["permission_overwrites"]}
            view = 1 << 10
            ctx.expect(
                {key for key, item in overwrites.items() if int(item["allow"]) & view},
                {FRIEND, ROLE_TICKET_MANAGER, ctx.discord.bot.user.id},
                "私人頻道只給開單者、管理角色與 bot 觀看",
            )
            ctx.expect(bool(int(overwrites[GUILD_ID]["deny"]) & view), True, "私人頻道拒絕 @everyone 觀看")

            next_number = ctx.db.get_ticket_lobby_snapshot(CHANNEL_GENERAL)["next_number"]
            duplicate = ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, FRIEND, mid, button)
            _contains(ctx, duplicate.text, f"你在這個大廳已經有私人頻道了：<#{cid}>", "同一成員重複開單的拒絕原因")
            ctx.expect(
                len([c for c in ctx.discord.requests[mark:] if c.method == "POST" and c.path == create.path]),
                1,
                "重複開單未建立第二個頻道",
            )
            ctx.expect(
                ctx.db.get_ticket_lobby_snapshot(CHANNEL_GENERAL)["next_number"], next_number, "重複開單不消耗流水號"
            )

            ctx.step("管理角色鎖定、重開並確認刪除")
            row = ctx.db.get_ticket_channel(cid)
            controls = row.view_message_id
            buttons = _buttons(ctx, controls)
            rejected = ctx.discord.press(GUILD_ID, cid, FIRST_USE, controls, buttons["鎖定頻道"])
            _contains(
                ctx,
                rejected.text,
                "只有頻道建立者、這個大廳的管理身分組或有管理頻道權限的人可以鎖定",
                "沒有權限的成員不能鎖定票單",
            )
            locked = ctx.discord.press(GUILD_ID, cid, TICKET_MANAGER, controls, buttons["鎖定頻道"])
            _contains(ctx, locked.text, "已鎖定頻道", "票單鎖定的 Discord 回覆")
            ctx.db.session.expire_all()
            ctx.expect(ctx.db.get_ticket_channel(cid).closed_at is not None, True, "票單鎖定時間寫入資料庫")
            reopened = ctx.discord.press(GUILD_ID, cid, TICKET_MANAGER, controls, _buttons(ctx, controls)["重新開啟"])
            _contains(ctx, reopened.text, "已重新開啟頻道", "票單重開的 Discord 回覆")
            ctx.db.session.expire_all()
            ctx.expect(ctx.db.get_ticket_channel(cid).closed_at, None, "重開後的票單資料列")
            closed_for_delete = ctx.discord.press(
                GUILD_ID, cid, TICKET_MANAGER, controls, _buttons(ctx, controls)["鎖定頻道"]
            )
            _contains(ctx, closed_for_delete.text, "已鎖定頻道", "刪除前再次鎖定票單")
            confirm = ctx.discord.press(GUILD_ID, cid, TICKET_MANAGER, controls, _buttons(ctx, controls)["刪除頻道"])
            _contains(ctx, confirm.text, "確定要刪除這個私人頻道", "票單二次確認")
            confirmation = _buttons(ctx, confirm.message_id)
            ctx.discord.press(
                GUILD_ID, cid, TICKET_MANAGER, confirm.message_id, confirmation["確認刪除（對話無法復原）"]
            )
            _until(lambda: ctx.db.get_ticket_channel(cid) is None, "確認刪除後移除票單資料列")
            ctx.expect(
                sum(c.method == "DELETE" and c.path == f"/channels/{cid}" for c in ctx.discord.requests[mark:]),
                1,
                "Discord 收到刪除私人頻道",
            )
        finally:
            ctx.db.session.rollback()
            owned = select(TicketChannel.channel_id).where(TicketChannel.lobby_channel_id == CHANNEL_GENERAL)
            for ticket in ctx.db.session.exec(owned).all():
                ctx.discord.clear_channel(ticket)
            ctx.db.session.execute(delete(TicketChannel).where(TicketChannel.lobby_channel_id == CHANNEL_GENERAL))
            ctx.db.session.execute(
                delete(TicketLobbyManagerRole).where(TicketLobbyManagerRole.lobby_channel_id == CHANNEL_GENERAL)
            )
            ctx.db.delete_ticket_lobby(CHANNEL_GENERAL)


@scenario("discord")
def ai_mention(ctx: Ctx) -> None:
    from starlib.ai_chat import access, memory, model, notices, persona, quota
    from starlib.database import AIKeyUsageDaily, AIMemberNotice, AIMemory, AIMessageLog, AIUsageDaily

    previous_key = quota.read_key_usage()
    before_enabled = access.guild_enabled(GUILD_ID)
    access.set_guild_enabled(GUILD_ID, True)
    log_query = select(AIMessageLog).where(
        AIMessageLog.guild_id == GUILD_ID, AIMessageLog.trigger_author_id == FIRST_USE
    )
    with ctx.discord.message_scope(), gemini() as (base_url, calls):
        try:
            ctx.step("Discord mention 走 Gemini SDK、回覆與資料庫")
            env = {
                "GOOGLE_GEMINI_BASE_URL": base_url,
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
                "PYDANTIC_AI_NO_BANNER": "1",
            }
            example = persona.PERSONA_PATH.with_name("persona.example.md").read_text(encoding="utf-8")
            with (
                patch.dict(os.environ, env),
                patch.object(model, "_models", {}),
                patch.object(persona, "_persona", lambda: example),
            ):
                request_id = ctx.discord.message(GUILD_ID, CHANNEL_GENERAL, FIRST_USE, f"<@{BOT_ID}> {FACT}")
                log = ctx.db.session.exec(log_query.where(AIMessageLog.trigger_message_id == request_id)).one_or_none()
                if log is None:
                    raise Failure(
                        f"AI 對話缺少紀錄，Gemini 收到 {len(calls)} 個請求；"
                        f"Discord 最近的 REST：{[(call.method, call.path) for call in ctx.discord.requests[-8:]]}"
                    )
                ctx.expect(log.outcome, "replied", "AI 對話寫入成功紀錄")
                _contains(ctx, log.reply_content, REPLY, "Discord mention 的 AI 回覆")
                [sent] = [
                    call
                    for call in ctx.discord.sent_messages(CHANNEL_GENERAL)
                    if (call.body.get("message_reference") or {}).get("message_id") == request_id
                ]
                ctx.expect(sent.body.get("allowed_mentions", {}).get("parse"), [], "AI 回覆不再 ping 使用者")
                _until(
                    lambda: (
                        notices.TEXTS["memory_hint"] in ctx.discord.message_snapshot(log.reply_message_id)["content"]
                    ),
                    "記憶寫入後 Discord 回覆補上告知",
                )
                ctx.expect(
                    [(item.content, item.source_guild_id) for item in memory.list_for(FIRST_USE)],
                    [(FACT, GUILD_ID)],
                    "AI 寫入發話者自己的記憶",
                )
                [usage] = ctx.db.session.exec(
                    select(AIUsageDaily).where(AIUsageDaily.guild_id == GUILD_ID, AIUsageDaily.user_id == FIRST_USE)
                ).all()
                ctx.expect(
                    (usage.calls, usage.tokens, quota.read_key_usage().calls - previous_key.calls),
                    (1, 32, 1),
                    "AI 成員用量、含記憶總 token 與主模型 key 呼叫數",
                )

                ctx.step("封鎖後的新 mention 不回覆、不呼叫模型")
                access.set_blocked(FIRST_USE, True, "E2E 封鎖")
                mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
                rest_mark = len(ctx.discord.requests)
                count = len(calls)
                blocked_id = ctx.discord.message(GUILD_ID, CHANNEL_GENERAL, FIRST_USE, f"<@{BOT_ID}> 這句不該觸發 AI")
                ctx.expect(len(calls) - count, 0, "封鎖成員的 Gemini 呼叫數")
                ctx.expect(len(ctx.discord.sent_messages(CHANNEL_GENERAL)) - mark, 0, "封鎖成員的 Discord 回覆數")
                reactions = f"/channels/{CHANNEL_GENERAL}/messages/{blocked_id}/reactions/"
                ctx.expect(
                    any(call.path.startswith(reactions) for call in ctx.discord.requests[rest_mark:]),
                    False,
                    "封鎖成員的訊息不加表情反應",
                )
                ctx.expect(
                    ctx.db.session.exec(log_query.where(AIMessageLog.trigger_message_id == blocked_id)).one_or_none(),
                    None,
                    "封鎖成員沒有 AI 回覆紀錄",
                )
        finally:
            ctx.db.session.rollback()
            access.set_blocked(FIRST_USE, False)
            access.set_guild_enabled(GUILD_ID, before_enabled)
            ctx.db.session.execute(
                delete(AIMessageLog).where(
                    AIMessageLog.guild_id == GUILD_ID, AIMessageLog.trigger_author_id == FIRST_USE
                )
            )
            for table in (AIMemory, AIMemberNotice, AIUsageDaily):
                ctx.db.session.execute(delete(table).where(table.user_id == FIRST_USE))
            if (key := ctx.db.get(AIKeyUsageDaily, (previous_key.day,))) is not None:
                if previous_key.calls:
                    key.calls = previous_key.calls
                else:
                    ctx.db.session.delete(key)
            ctx.db.session.commit()
            quota.load()
