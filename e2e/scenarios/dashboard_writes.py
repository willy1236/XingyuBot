"""後台寫入情境使用真實 PostgreSQL 與連到本機的 DiscordBot。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete

from e2e.context import Ctx
from e2e.fakes import (
    CHANNEL_ANNOUNCE,
    CHANNEL_GENERAL,
    CHANNEL_VOICE,
    FRIEND,
    GUILD_ID,
    ROLE_MEMBER,
    TICKET_CATEGORY,
    USER,
)
from e2e.scenarios import scenario
from starlib.database import Giveaway, GiveawayUser, GuildSetting, TicketLobbyManagerRole, WarningType

GUILD = f"/dashboard/guilds/{GUILD_ID}"


def _buttons(message: dict) -> list[dict]:
    return [button for row in message["components"] for button in row["components"]]


@scenario("api")
def guild_settings_write(ctx: Ctx) -> None:
    url = f"{GUILD}/settings"
    field = "voice_time_counter"
    had_row = ctx.db.get_guild_setting_fresh(GUILD_ID) is not None
    original = ctx.api("GET", url)[field]
    changed = not original
    try:
        ctx.step("從後台切換語音時數統計並重讀資料庫")
        ctx.api("PUT", url, json={"values": {field: changed}, "original": {field: original}})
        row = ctx.db.get_guild_setting_fresh(GUILD_ID)
        ctx.expect(row.voice_time_counter if row else None, changed, "語音時數開關寫入資料庫")

        ctx.step("過期的基本設定不覆蓋已儲存的值")
        stale = ctx.api("PUT", url, expect=409, json={"values": {field: original}, "original": {field: original}})
        ctx.expect(stale["error"], "conflict", "基本設定版本衝突原因")
        ctx.expect(ctx.api("GET", url)[field], changed, "基本設定衝突後維持新值")
    finally:
        ctx.db.session.rollback()
        if had_row:
            current = ctx.api("GET", url)[field]
            if current != original:
                ctx.api("PUT", url, json={"values": {field: original}, "original": {field: current}})
        elif (row := ctx.db.get(GuildSetting, (GUILD_ID,))) is not None:
            ctx.db.delete(row)
            ctx.db.refresh_voice_time_counter_cache()


@scenario("api")
def dynamic_voice_write(ctx: Ctx) -> None:
    url = f"{GUILD}/dynamic-voice"
    first = {"channel_id": str(CHANNEL_VOICE), "template": "{member} 的房間"}
    latest = {**first, "template": "{member} 的會議室"}
    try:
        ctx.step("把 Discord 語音頻道設為動態語音大廳")
        ctx.expect(ctx.api("GET", url)["lobby"], None, "初始沒有動態語音大廳")
        options = ctx.api("GET", f"{url}/options")["channels"]
        ctx.expect(str(CHANNEL_VOICE) in {item["id"] for item in options}, True, "可選大廳包含語音頻道")
        ctx.api("PUT", url, json={"values": first})
        ctx.api("PUT", url, json={"values": latest, "original": first})
        row = ctx.db.get_dynamic_voice_lobby_fresh(GUILD_ID)
        ctx.expect(
            (row.channel_id, row.default_room_name) if row else None,
            (CHANNEL_VOICE, latest["template"]),
            "動態語音大廳寫入資料庫",
        )

        ctx.step("舊表單刪除大廳時收到 409，重讀後才可刪除")
        stale = ctx.api("DELETE", url, expect=409, json={"original": first})
        ctx.expect(stale["error"], "conflict", "動態語音大廳版本衝突原因")
        ctx.expect(ctx.api("GET", url)["lobby"]["template"], latest["template"], "衝突後的大廳樣板")
        ctx.api("DELETE", url, json={"original": latest})
        ctx.expect(ctx.db.get_dynamic_voice_lobby_fresh(GUILD_ID), None, "刪除後的大廳資料列")
    finally:
        if ctx.db.get_dynamic_voice_lobby_fresh(GUILD_ID) is not None:
            ctx.db.remove_dynamic_voice_lobby(GUILD_ID)


@scenario("api")
def reaction_role_write(ctx: Ctx) -> None:
    url = f"{GUILD}/reaction-roles"
    title = "領取成員身分組"
    button = {"role_id": str(ROLE_MEMBER), "title": title, "style": 1}
    message = {"content": "請選身分組 @everyone"}
    body = {"target": {"kind": "new", "channel_id": str(CHANNEL_GENERAL)}, "message": message, "buttons": [button]}
    mid = None
    with ctx.discord.message_scope():
        try:
            ctx.step("從後台建立反應身分組及 Discord 按鈕")
            mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
            mid = int(ctx.api("POST", url, json=body)["message_id"])
            sent = ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:]
            ctx.expect(len(sent), 1, "新身分組訊息數")
            ctx.expect(sent[0].body["content"], message["content"], "Discord 收到的身分組訊息")
            ctx.expect(sent[0].body.get("allowed_mentions", {}).get("parse"), [], "身分組訊息禁止 mention")
            [published] = _buttons(ctx.discord.message_snapshot(mid))
            ctx.expect(
                (published["label"], published["custom_id"]),
                (title, f"ReactionRole_{mid}_{ROLE_MEMBER}"),
                "Discord 收到的身分組按鈕",
            )
            row = ctx.db.get_reaction_role_snapshot(mid)
            ctx.expect(
                (row["guild_id"], row["channel_id"], row["buttons"][0]["role_id"]),
                (GUILD_ID, CHANNEL_GENERAL, ROLE_MEMBER),
                "身分組訊息和按鈕寫入資料庫",
            )

            ctx.step("Discord 403 拒絕編輯時保留原始按鈕及資料")
            detail_url = f"{url}/{mid}"
            detail = ctx.api("GET", detail_url)
            original = {"content_json": detail["content_json"], "buttons": detail["buttons"]}
            edited = {"message": message, "buttons": [{**button, "title": "已更新"}], "original": original}
            with ctx.discord.reject("PATCH", f"/channels/{CHANNEL_GENERAL}/messages/{mid}", 403):
                failed = ctx.api("PUT", detail_url, expect=502, json=edited)
            ctx.expect(
                (failed["error"], failed["message"]),
                ("discord_error", "E2E Discord HTTP 403"),
                "身分組編輯的 Discord 403 原因",
            )
            ctx.expect(ctx.db.get_reaction_role_snapshot(mid), row, "Discord 拒絕後保留身分組資料")
            ctx.expect(_buttons(ctx.discord.message_snapshot(mid))[0]["label"], title, "Discord 拒絕後保留原始按鈕")
            ctx.api("PUT", detail_url, json=edited)
            ctx.expect(
                ctx.db.get_reaction_role_snapshot(mid)["buttons"][0]["title"], "已更新", "身分組按鈕更新寫入資料庫"
            )
            ctx.expect(_buttons(ctx.discord.message_snapshot(mid))[0]["label"], "已更新", "Discord 身分組按鈕已更新")
        finally:
            if mid is not None:
                ctx.db.delete_reaction_role_message(mid)


@scenario("api")
def ticket_lobby_write(ctx: Ctx) -> None:
    url = f"{GUILD}/tickets/lobbies"
    detail_url = f"{url}/{CHANNEL_GENERAL}"
    first = {
        "lobby_channel": {"kind": "existing", "id": str(CHANNEL_GENERAL)},
        "ticket_category_id": str(TICKET_CATEGORY),
        "manager_role_ids": [str(ROLE_MEMBER)],
        "name_prefix": "case",
        "message": {"content": "按鈕可建立票單"},
        "button_label": "開單",
    }
    with ctx.discord.message_scope():
        try:
            ctx.step("建立可開單的票單大廳")
            mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
            mid = int(ctx.api("POST", url, json=first)["message_id"])
            sent = ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:]
            ctx.expect(len(sent), 1, "票單大廳的 Discord 訊息數")
            ctx.expect(sent[0].body.get("allowed_mentions", {}).get("parse"), [], "票單大廳禁止 mention")
            ctx.expect(
                _buttons(ctx.discord.message_snapshot(mid))[0]["custom_id"],
                f"create_ticket_{CHANNEL_GENERAL}",
                "Discord 票單大廳的開單按鈕",
            )
            row = ctx.db.get_ticket_lobby_snapshot(CHANNEL_GENERAL)
            ctx.expect(
                (row["message_id"], row["ticket_category_id"], row["manager_role_ids"]),
                (mid, TICKET_CATEGORY, [ROLE_MEMBER]),
                "票單大廳資料寫入資料庫",
            )
            original = ctx.api("GET", detail_url)["original"]
            edited = {**first, "name_prefix": "updated", "button_label": "請開單", "original": original}

            ctx.step("Discord 403 時票單大廳不覆蓋原設定")
            with ctx.discord.reject("PATCH", f"/channels/{CHANNEL_GENERAL}/messages/{mid}", 403):
                failed = ctx.api("PUT", detail_url, expect=502, json=edited)
            ctx.expect(
                (failed["error"], failed["message"]),
                ("discord_error", "E2E Discord HTTP 403"),
                "票單大廳編輯的 Discord 403 原因",
            )
            ctx.expect(ctx.db.get_ticket_lobby_snapshot(CHANNEL_GENERAL), row, "Discord 403 後保留票單大廳資料")
            ctx.expect(
                _buttons(ctx.discord.message_snapshot(mid))[0]["label"], "開單", "Discord 403 後保留舊的開單按鈕"
            )

            ctx.step("更新大廳並拒絕過期版本的刪除請求")
            ctx.api("PUT", detail_url, json=edited)
            updated = ctx.api("GET", detail_url)["original"]
            ctx.expect(updated["name_prefix"], "updated", "票單大廳新前綴")
            ctx.expect(_buttons(ctx.discord.message_snapshot(mid))[0]["label"], "請開單", "更新後的 Discord 開單按鈕")
            stale = ctx.api("DELETE", detail_url, expect=409, json={"original": original})
            ctx.expect(stale["error"], "conflict", "票單大廳版本衝突原因")
            ctx.expect(ctx.db.get_ticket_lobby_snapshot(CHANNEL_GENERAL)["removed_at"], None, "過期刪除保留大廳")
            ctx.expect(
                ctx.api("DELETE", detail_url, json={"original": updated}),
                {"removed": True, "button_removed": True},
                "移除票單大廳的結果",
            )
            ctx.expect(_buttons(ctx.discord.message_snapshot(mid)), [], "移除大廳後清掉 Discord 開單按鈕")
        finally:
            ctx.db.session.rollback()
            ctx.db.session.execute(
                delete(TicketLobbyManagerRole).where(TicketLobbyManagerRole.lobby_channel_id == CHANNEL_GENERAL)
            )
            ctx.db.delete_ticket_lobby(CHANNEL_GENERAL)


@scenario("api")
def giveaway_end_redraw(ctx: Ctx) -> None:
    with ctx.discord.message_scope():
        mid = ctx.discord.seed_message(CHANNEL_GENERAL, "抽獎入口")
        now = datetime.now(UTC)
        row = Giveaway(
            guild_id=GUILD_ID,
            channel_id=CHANNEL_GENERAL,
            message_id=mid,
            creator_id=USER,
            prize_name="E2E 測試獎品",
            winner_count=1,
            created_at=now,
            end_at=now + timedelta(hours=1),
        )
        ctx.db.add(row)
        giveaway_id = row.id
        url = f"{GUILD}/giveaways/{giveaway_id}"
        people = {USER, FRIEND}
        try:
            for uid in people:
                ctx.db.add(GiveawayUser(giveaway_id=giveaway_id, user_id=uid, user_weight=1, join_at=now))
            ctx.step("未開獎不能重抽，開獎後寫入一名得獎者")
            refused = ctx.api("POST", f"{url}/redraw", expect=409, json={})
            ctx.expect(refused["error"], "giveaway_not_ended", "未開獎時的重抽拒絕原因")
            mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
            ctx.expect(ctx.api("POST", f"{url}/end", json={})["announce_failure"], None, "第一次抽獎公告")
            ctx.expect(ctx.db.get_giveaway_fresh(giveaway_id).is_on, False, "開獎後資料庫標記結束")
            ctx.db.session.expire_all()
            winners = {u.user_id for u in ctx.db.get_giveaway_users(giveaway_id) if u.is_winner}
            ctx.expect(len(winners), 1, "第一次開獎的資料庫得獎人數")
            [winner] = winners
            [first_announcement] = ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:]
            ctx.expect(f"恭喜 <@{winner}>" in first_announcement.body["content"], True, "第一次開獎的 Discord 公告")
            fields = ctx.discord.message_snapshot(mid)["embeds"][0]["fields"]
            ctx.expect(
                [field["value"] for field in fields if field["name"] == "得獎者"],
                [f"<@{winner}>"],
                "Discord 抽獎訊息的得獎者",
            )

            ctx.step("指定重抽得獎者，由另一位參加者替補")
            mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
            response = ctx.api("POST", f"{url}/redraw", json={"winner_user_id": str(winner)})
            ctx.expect((response["status"], response["announce_failure"]), ("ok", None), "抽獎重抽與 Discord 公告結果")
            ctx.expect(ctx.db.get_giveaway_fresh(giveaway_id).redraw_count, 1, "重抽次數寫入資料庫")
            ctx.db.session.expire_all()
            replacement = {u.user_id for u in ctx.db.get_giveaway_users(giveaway_id) if u.is_winner}
            ctx.expect(replacement, people - winners, "重抽後的資料庫得獎者")
            [expected] = replacement
            [sent] = ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:]
            ctx.expect(f"重新抽獎：恭喜 <@{expected}>" in sent.body["content"], True, "重抽 Discord 公告包含替補得獎者")
            ctx.expect(sent.body.get("allowed_mentions", {}).get("parse"), ["users"], "抽獎公告只允許使用者 mention")
        finally:
            ctx.db.session.rollback()
            ctx.db.session.execute(delete(GiveawayUser).where(GiveawayUser.giveaway_id == giveaway_id))
            ctx.db.session.execute(delete(Giveaway).where(Giveaway.id == giveaway_id))
            ctx.db.session.commit()


@scenario("api")
def warning_write(ctx: Ctx) -> None:
    url = f"{GUILD}/warnings"
    reason = "E2E 後台警告"
    warning_id = None
    with ctx.discord.message_scope():
        try:
            ctx.step("新增伺服器內警告並發布 Discord 公告")
            mark = len(ctx.discord.sent_messages(CHANNEL_ANNOUNCE))
            response = ctx.api(
                "POST",
                url,
                json={
                    "kind": "warning",
                    "user_id": str(FRIEND),
                    "reason": f"  {reason}  ",
                    "announce_channel_id": str(CHANNEL_ANNOUNCE),
                },
            )
            ctx.expect((response["result"]["ok"], response["announce_error"]), (True, None), "新增警告與公告結果")
            warning_id = response["result"]["warning_id"]
            row = ctx.db.get_warning(warning_id)
            ctx.expect(
                (row.discord_id, row.moderate_user, row.moderate_type, row.guild_only, row.reason) if row else None,
                (FRIEND, USER, WarningType.Warning, True, reason),
                "警告寫入資料庫的對象、執行者與原因",
            )
            [sent] = ctx.discord.sent_messages(CHANNEL_ANNOUNCE)[mark:]
            ctx.expect(
                sent.body.get("allowed_mentions"), {"parse": [], "users": [FRIEND]}, "警告公告只允許通知受警告者"
            )
            ctx.expect(reason in sent.body["embeds"][0]["description"], True, "警告公告包含紀錄原因")

            ctx.step("從後台移除警告並重讀資料庫")
            ctx.expect(ctx.api("DELETE", f"{url}/{warning_id}"), {"ok": True}, "移除警告的結果")
            ctx.expect(ctx.db.get_warning(warning_id), None, "移除後的警告資料列")
        finally:
            if warning_id is not None and ctx.db.get_warning(warning_id) is not None:
                ctx.db.remove_warning(warning_id)
