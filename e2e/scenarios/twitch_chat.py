"""Twitch 聊天室情境從 IRC 收發，使用真正的 Twitch bot 與暫時資料庫。"""

from sqlmodel import Session

from e2e.context import Ctx
from e2e.fake_twitch import Chatter
from e2e.scenarios import scenario
from e2e.twitch import CHANNEL, chat_bot
from starlib.database import TwitchChatCommand

VIEWER = Chatter(920000112, "viewer")
VIP = Chatter(920000113, "vip_viewer", "vip")
OTHER_VIP = Chatter(920000114, "other_vip", "vip")
MOD = Chatter(920000115, "moderator", "moderator")


@scenario("twitch")
def twitch_chat_custom_command(ctx: Ctx) -> None:
    vip = TwitchChatCommand(
        twitch_id=CHANNEL.id,
        name="viphello",
        response="歡迎 {user}，第 {count} 次",
        permission="vip",
        global_cooldown=120,
    )
    public = TwitchChatCommand(twitch_id=CHANNEL.id, name="hello", response="哈囉 {user}", global_cooldown=0)
    ctx.step("啟動 Twitch bot 並等待它加入聊天室")
    with chat_bot(ctx.db, vip, public) as twitch:
        ctx.step("一般觀眾不能使用 VIP 指令，VIP 可以獲得回覆")
        denied = twitch.send("!viphello", user=VIEWER)
        ctx.expect(twitch.reply(denied, timeout=1), None, "VIP 指令不回覆一般觀眾")
        first = twitch.send("!viphello", user=VIP)
        ctx.expect(twitch.reply(first), "歡迎 vip_viewer，第 1 次", "VIP 可觸發指令")
        open_to_all = twitch.send("!hello", user=VIEWER)
        ctx.expect(twitch.reply(open_to_all), "哈囉 viewer", "一般觀眾可觸發公開指令")

        ctx.step("全體冷卻擋下其他 VIP，mod 可連續執行")
        cooling = twitch.send("!viphello", user=OTHER_VIP)
        ctx.expect(twitch.reply(cooling, timeout=1), None, "其他 VIP 共用全體冷卻")
        for count in (2, 3):
            allowed = twitch.send("!viphello", user=MOD)
            ctx.expect(twitch.reply(allowed), f"歡迎 moderator，第 {count} 次", "mod 不受冷卻限制")
        with Session(ctx.db.engine) as session:
            row = session.get(TwitchChatCommand, (CHANNEL.id, "viphello"))
            ctx.expect(row.use_count if row else None, 3, "只有獲准的指令計入使用次數")
