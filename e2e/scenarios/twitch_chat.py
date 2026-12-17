"""Twitch 聊天室情境從 IRC 收發，使用真正的 Twitch bot 與暫時資料庫。"""

import httpx
from sqlmodel import Session, select

from e2e.context import SESSION_COOKIE, Ctx, wait_until
from e2e.fake_twitch import BOT_ID, CATEGORY, CATEGORY_ID, INITIAL_GAME, INITIAL_TITLE, Chatter
from e2e.scenarios import scenario
from e2e.twitch import chat_bot
from starlib.database import (
    DashboardSession,
    TwitchChannelAudit,
    TwitchChatCommand,
    TwitchEnforcementLog,
    TwitchEventResponse,
    TwitchModerationFilter,
)
from tests.helpers.dashboard_setup import make_twitch_session

VIEWER = Chatter(920000112, "viewer")
VIP = Chatter(920000113, "vip_viewer", "vip")
OTHER_VIP = Chatter(920000114, "other_vip", "vip")
MOD = Chatter(920000115, "moderator", "moderator")
CUSTOM = Chatter(920000111, "e2e_custom", "broadcaster")
ADD_COMMAND = Chatter(920000116, "e2e_add", "broadcaster")
LINK_FILTER = Chatter(920000117, "e2e_filter", "broadcaster")
STREAM_INFO = Chatter(920000118, "e2e_stream", "broadcaster")


def start_chat(db, *, eventsub: bool):
    vip = TwitchChatCommand(
        twitch_id=CUSTOM.id,
        name="viphello",
        response="歡迎 {user}，第 {count} 次",
        permission="vip",
        global_cooldown=120,
    )
    public = TwitchChatCommand(twitch_id=CUSTOM.id, name="hello", response="哈囉 {user}", global_cooldown=0)
    link = TwitchModerationFilter(
        twitch_id=LINK_FILTER.id,
        kind="link",
        enabled=True,
        exempt_level="vip",
        params={"whitelist": []},
        stages=[{"action": "delete", "duration": None}],
        silent=True,
    )
    channels, topics = (CUSTOM, ADD_COMMAND, LINK_FILTER, STREAM_INFO), {}
    settings: tuple[TwitchChatCommand | TwitchModerationFilter | TwitchEventResponse, ...] = (vip, public, link)
    if eventsub:
        from e2e.scenarios.eventsub import EVENT_CHANNELS, INVALID, RAID, RAID_TEMPLATE, TOPICS

        channels += EVENT_CHANNELS
        topics = TOPICS
        settings += (
            TwitchEventResponse(twitch_id=RAID.id, event_kind="raid", enabled=True, template=RAID_TEMPLATE),
            TwitchEventResponse(
                twitch_id=INVALID.id, event_kind="stream_online", enabled=True, template="E2E 開台回應"
            ),
        )
    return chat_bot(db, channels, settings, topics)


@scenario("twitch")
def twitch_chat_custom_command(ctx: Ctx) -> None:
    twitch = ctx.twitch
    assert twitch is not None
    ctx.step("一般觀眾不能使用 VIP 指令，VIP 可以獲得回覆")
    denied = twitch.send(CUSTOM, "!viphello", user=VIEWER)
    ctx.expect(twitch.reply(denied, timeout=1), None, "VIP 指令不回覆一般觀眾")
    first = twitch.send(CUSTOM, "!viphello", user=VIP)
    ctx.expect(twitch.reply(first), "歡迎 vip_viewer，第 1 次", "VIP 可觸發指令")
    open_to_all = twitch.send(CUSTOM, "!hello", user=VIEWER)
    ctx.expect(twitch.reply(open_to_all), "哈囉 viewer", "一般觀眾可觸發公開指令")

    ctx.step("全體冷卻擋下其他 VIP，mod 可連續執行")
    cooling = twitch.send(CUSTOM, "!viphello", user=OTHER_VIP)
    ctx.expect(twitch.reply(cooling, timeout=1), None, "其他 VIP 共用全體冷卻")
    for count in (2, 3):
        allowed = twitch.send(CUSTOM, "!viphello", user=MOD)
        ctx.expect(twitch.reply(allowed), f"歡迎 moderator，第 {count} 次", "mod 不受冷卻限制")
    with Session(ctx.db.engine) as session:
        row = session.get(TwitchChatCommand, (CUSTOM.id, "viphello"))
        ctx.expect(row.use_count if row else None, 3, "只有獲准的指令計入使用次數")


@scenario("twitch")
def twitch_chat_add_command(ctx: Ctx) -> None:
    twitch = ctx.twitch
    assert twitch is not None
    command, response = "welcome", "歡迎 {user}"
    ctx.step("mod 從聊天室新增指令並寫入資料庫")
    message = twitch.send(ADD_COMMAND, f"!add_cmd {command} {response}", user=MOD)
    ctx.expect(twitch.reply(message), f"已新增指令：{command}", "mod 新增指令的回覆")
    with Session(ctx.db.engine) as session:
        row = session.get(TwitchChatCommand, (ADD_COMMAND.id, command))
        ctx.expect((row.response, row.permission) if row else None, (response, "everyone"), "聊天室新增指令寫入資料庫")
        audit = session.exec(select(TwitchChannelAudit).where(TwitchChannelAudit.twitch_id == ADD_COMMAND.id)).one()
        ctx.expect(
            (audit.source, audit.action, audit.actor_id), ("chat", "create", str(MOD.id)), "新增指令的稽核操作者"
        )

    ctx.step("實況主可在後台看見新指令，一般觀眾可立即使用")
    sid = make_twitch_session(ctx.db, str(ADD_COMMAND.id), "e2e-chat-command-owner", login=ADD_COMMAND.login)
    try:
        dashboard = httpx.get(
            f"{ctx.args.api_url}/dashboard/channels/{ADD_COMMAND.id}/commands",
            cookies={SESSION_COOKIE: sid},
            headers={"Origin": ctx.args.frontend_url},
            verify=False,
            timeout=10,
            trust_env=False,
        )
        ctx.expect(dashboard.status_code, 200, f"實況主讀取後台指令：{dashboard.text[:200]}")
        data = dashboard.json()
        ctx.expect(
            [(row["name"], row["response"]) for row in data["commands"]],
            [(command, response)],
            "後台顯示聊天室新增的指令",
        )
        trigger = twitch.send(ADD_COMMAND, f"!{command}", user=VIEWER)
        ctx.expect(twitch.reply(trigger), "歡迎 viewer", "一般觀眾可立即使用新增的指令")
    finally:
        with Session(ctx.db.engine) as session:
            row = session.get(DashboardSession, sid)
            if row is not None:
                session.delete(row)
                session.commit()


@scenario("twitch")
def twitch_chat_link_enforcement(ctx: Ctx) -> None:
    twitch = ctx.twitch
    assert twitch is not None

    def record(message: str):
        with Session(ctx.db.engine) as session:
            return session.exec(
                select(TwitchEnforcementLog).where(
                    TwitchEnforcementLog.twitch_id == LINK_FILTER.id, TwitchEnforcementLog.message == message
                )
            ).one_or_none()

    first = "https://unapproved.example/first"
    ctx.step("刪除新觀眾的連結訊息並記錄成功")
    first_id = twitch.send(LINK_FILTER, first, user=VIEWER, first_message=True)
    allowed = wait_until(lambda: record(first), "連結刪除稽核列")
    ctx.expect(
        (allowed.filter, allowed.action, allowed.user_id, allowed.status),
        ("link", "delete", VIEWER.id, "ok"),
        "連結刪除成功的稽核列",
    )

    second = "https://unapproved.example/second"
    ctx.step("Helix 拒絕刪除另一則連結時記錄失敗")
    with twitch.reject_chat_delete(LINK_FILTER):
        second_id = twitch.send(LINK_FILTER, second, user=VIEWER)
        refused = wait_until(lambda: record(second), "連結刪除失敗的稽核列")
        ctx.expect(
            (refused.action, refused.strike, refused.status), ("delete", 2, "failed"), "Twitch 拒絕執法必須記成失敗"
        )
    calls = [call.query for call in twitch.helix_calls if call.path == "moderation/chat" and call.method == "DELETE"]
    ctx.expect(
        calls,
        [
            {"broadcaster_id": str(LINK_FILTER.id), "moderator_id": str(BOT_ID), "message_id": mid}
            for mid in (first_id, second_id)
        ],
        "Helix 只收到兩次指定訊息 ID 的刪除請求",
    )


@scenario("twitch")
def twitch_chat_stream_info(ctx: Ctx) -> None:
    twitch = ctx.twitch
    assert twitch is not None
    ctx.step("一般觀眾可查詢標題與分類，修改請求被拒")
    for command, label, initial in (("title", "標題", INITIAL_TITLE), ("game", "分類", INITIAL_GAME)):
        lookup = twitch.send(STREAM_INFO, f"!{command}", user=VIEWER)
        ctx.expect(twitch.reply(lookup), f"目前{label}：{initial}", f"一般觀眾可查詢{label}")
        denied = twitch.send(STREAM_INFO, f"!{command} {CATEGORY}", user=VIEWER)
        ctx.expect(twitch.reply(denied), "權限不足：只有實況主或 mod 能修改實況資訊", "一般觀眾修改實況資訊被拒")
    ctx.expect(
        [c for c in twitch.helix_calls if c.path == "channels" and c.method == "PATCH"], [], "觀眾的修改不送到 Helix"
    )

    ctx.step("mod 以實況主授權更新標題與分類，並重新查詢")
    title = "E2E 新標題"
    changed = twitch.send(STREAM_INFO, f"!title {title}", user=MOD)
    ctx.expect(twitch.reply(changed), f"標題已更新：{title}", "mod 修改標題的回覆")
    changed = twitch.send(STREAM_INFO, f"!game {CATEGORY}", user=MOD)
    ctx.expect(twitch.reply(changed), f"分類已改成：{CATEGORY}", "mod 選中名稱完全相同的分類")
    calls = [(c.query, c.body) for c in twitch.helix_calls if c.path == "channels" and c.method == "PATCH"]
    query = {"broadcaster_id": str(STREAM_INFO.id)}
    ctx.expect(calls, [(query, {"title": title}), (query, {"game_id": CATEGORY_ID})], "Helix 收到正確的頻道與實況資訊")
    for command, label, value in (("title", "標題", title), ("game", "分類", CATEGORY)):
        lookup = twitch.send(STREAM_INFO, f"!{command}", user=VIEWER)
        ctx.expect(twitch.reply(lookup), f"目前{label}：{value}", f"重新查詢 Helix 取得新{label}")
