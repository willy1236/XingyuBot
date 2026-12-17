"""API 情境：httpx 帶 session cookie 與 Origin，打後台的 HTTP 介面。"""

from __future__ import annotations

import csv
import io

import httpx
from sqlmodel import select

from e2e.context import SESSION_COOKIE, Ctx
from e2e.fakes import CHANNEL_ANNOUNCE, CHANNEL_GENERAL, FRIEND, GUILD_ID, SINGLE_PERMISSION_MEMBERS, USER
from e2e.scenarios import scenario
from starlib.database import DashboardSession, NotifyChannelType, Poll
from starServer.dashboard import notify_cooldown
from tests.helpers.dashboard_setup import make_session

#: API 情境與 dashboard 情境各用不同的通知種類，免得第二個遇到「已存在」
NOTIFY_TYPE = NotifyChannelType.JoinLog


@scenario("api")
def notify_save(ctx: Ctx) -> None:
    guild = f"/dashboard/guilds/{GUILD_ID}"
    key = f"channel:{int(NOTIFY_TYPE)}"
    url = f"{guild}/channel-notifies/{key}"
    test_url = f"{guild}/notifies/test"
    test_body = {"kind": "channel", "notify_type": key}
    original = {"channel_id": str(CHANNEL_ANNOUNCE)}
    updated = {"channel_id": str(CHANNEL_GENERAL)}
    with ctx.discord.message_scope():
        try:
            ctx.step("新增通知並改到一般頻道")
            ctx.api("PUT", url, json={"values": original})
            ctx.api("PUT", url, json={"values": updated, "original": original})
            saved = ctx.db.get_notify_channel_fresh(GUILD_ID, NOTIFY_TYPE)
            ctx.expect(saved.channel_id if saved else None, CHANNEL_GENERAL, "通知寫入資料庫的頻道")

            ctx.step("過期的通知表單被拒絕")
            conflict = ctx.api("PUT", url, expect=409, json={"values": original, "original": original})
            ctx.expect(conflict["error"], "conflict", "通知版本衝突原因")
            items = ctx.api("GET", f"{guild}/notifies")["channel_notifies"]
            item = next((i for i in items if i["key"] == key), None)
            ctx.expect(item["channel"]["name"] if item else None, "一般", "衝突後的通知清單")

            ctx.step("Discord 拒絕試送之後可以立刻重試")
            with ctx.discord.reject("POST", f"/channels/{CHANNEL_GENERAL}/messages", 403):
                failed = ctx.api("POST", test_url, expect=502, json=test_body)
            ctx.expect(failed["error"], "send_failed", "通知試送遭 Discord 拒絕的原因")
            ctx.expect(failed["reason"], "bot 沒有在該頻道發訊息的權限", "通知 REST 403 的提示")
            mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
            ctx.api("POST", test_url, json=test_body)
            sent = ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:]
            ctx.expect(len(sent), 1, "試送通知的訊息數")
            ctx.expect(sent[0].body["content"].splitlines()[0], "【測試通知】", "Discord 試送標示")
            ctx.expect(sent[0].body.get("allowed_mentions", {}).get("parse"), [], "通知試送禁止所有 mention")

            ctx.api("DELETE", url, json={"original": updated})
            ctx.expect(ctx.db.get_notify_channel_fresh(GUILD_ID, NOTIFY_TYPE), None, "刪除後的通知資料列")
        finally:
            if ctx.db.get_notify_channel_fresh(GUILD_ID, NOTIFY_TYPE) is not None:
                ctx.db.remove_notify_channel(GUILD_ID, NOTIFY_TYPE)
            notify_cooldown._state.pop(notify_cooldown.cooldown_key(GUILD_ID, key, None), None)


@scenario("api")
def poll_create(ctx: Ctx) -> None:
    url = f"/dashboard/guilds/{GUILD_ID}/polls"
    title = "E2E 午餐投票"
    body = {
        "channel_id": str(CHANNEL_GENERAL),
        "title": title,
        "options": ["拉麵", "咖哩"],
        "show_name": True,
        "check_results_in_advance": False,
    }
    manager_sid = "e2e-poll-manager"
    ctx.step("讀取發起表單的頻道選項")
    options = ctx.api("GET", f"{url}/options")
    ctx.expect(str(CHANNEL_GENERAL) in [c["id"] for c in options["channels"]], True, "選項含一般頻道")
    owned = select(Poll.poll_id).where(Poll.guild_id == GUILD_ID, Poll.title == title)
    with ctx.discord.message_scope():
        try:
            ctx.step("Discord 403 時投票資料回復")
            with ctx.discord.reject("POST", f"/channels/{CHANNEL_GENERAL}/messages", 403):
                failed = ctx.api("POST", url, expect=400, json=body)
            ctx.expect(
                (failed["error"], failed["message_failure"]), ("poll_send_failed", "no_permission"), "投票發送失敗原因"
            )
            ctx.expect(ctx.db.session.exec(owned).all(), [], "Discord 403 後沒有殘留投票")

            ctx.step("建立投票並確認訊息與資料列")
            created = ctx.api("POST", url, json=body)
            poll_id = created["poll_id"]
            message_id = int(created["message_url"].rsplit("/", 1)[-1])
            row = ctx.db.get_poll_fresh(poll_id)
            ctx.expect((row.title, row.message_id), (title, message_id), "投票資料列的標題與訊息 ID")
            polls = ctx.api("GET", url)
            ctx.expect(poll_id in [p["id"] for p in polls["polls"]], True, "投票列表含剛建立的投票")
            message = ctx.discord.message_snapshot(message_id)
            vote_id = next(
                button["custom_id"]
                for group in message["components"]
                for button in group["components"]
                if button["label"] == "拉麵"
            )

            ctx.step("按下投票選項並確認結算前匯出被拒絕")
            reply = ctx.discord.press(GUILD_ID, CHANNEL_GENERAL, FRIEND, message_id, vote_id)
            ctx.expect((reply.ephemeral, "已投票給 拉麵 1 票" in reply.text), (True, True), "投票成功的私密回覆")
            export_url = f"{url}/{poll_id}/export.csv"
            ctx.expect(ctx.api("GET", export_url, expect=403)["error"], "results_hidden", "結算前的匯出拒絕原因")

            ctx.step("具備 Manage Messages 的非發起人不能結算")
            manager_id = SINGLE_PERMISSION_MEMBERS["messages"][0]
            make_session(ctx.db, user_id=str(manager_id), session_id=manager_sid)
            refused = httpx.post(
                f"{ctx.args.api_url}{url}/{poll_id}/end",
                json={},
                headers={"Origin": ctx.args.frontend_url},
                cookies={SESSION_COOKIE: manager_sid},
                verify=False,
                timeout=30,
            )
            ctx.expect(
                (refused.status_code, refused.json().get("error")),
                (403, "not_poll_manager"),
                "非發起人結算投票的拒絕原因",
            )
            ctx.expect(ctx.db.get_poll_fresh(poll_id).end_at, None, "拒絕非發起人後的投票仍未結算")

            ctx.step("由後台結算並匯出結果")
            result = ctx.api("POST", f"{url}/{poll_id}/end", json={})
            ctx.expect((result["status"], result["message_failure"]), ("ok", None), "後台結算與 Discord 訊息更新")
            ctx.expect(ctx.db.get_poll_fresh(poll_id).end_at is not None, True, "投票結算寫入時間")
            ctx.expect(ctx.discord.message_snapshot(message_id)["components"], [], "結算後移除 Discord 投票按鈕")
            exported = ctx.request("GET", export_url)
            ctx.expect(exported.headers["content-type"].split(";", 1)[0], "text/csv", "投票匯出媒體格式")
            rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
            ctx.expect(rows[:3], [["選項", "票數"], ["拉麵", "1"], ["咖哩", "0"]], "匯出的票數")
            ctx.expect(rows[-1][:4], ["Friend", str(FRIEND), "拉麵", "1"], "匯出的投票人及票權重")
        finally:
            ctx.db.session.rollback()
            if (session := ctx.db.get(DashboardSession, (manager_sid,))) is not None:
                ctx.db.delete(session)
            for poll_id in ctx.db.session.exec(owned).all():
                ctx.db.delete_poll(poll_id)


@scenario("api")
def personal_voice(ctx: Ctx) -> None:
    ctx.step("讀取個人區語音時數")
    items = ctx.api("GET", f"/dashboard/personal/records/voice?discord_id={USER}")["items"]
    ctx.expect(len(items), 1, "有紀錄的伺服器數")
    item = items[0]
    ctx.expect((item["minutes"], item["rank"], item["ranked"]), (125, 2, 3), "語音分鐘、名次與排行人數")
