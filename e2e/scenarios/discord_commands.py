"""Discord 指令情境：從假 gateway 送斜線指令給真的 DiscordBot，驗資料庫與 bot 的回覆。"""

from __future__ import annotations

from e2e.context import Ctx, Failure
from e2e.fakes import FRIEND, GUILD_ID, SINGLE_PERMISSION_MEMBERS, USER
from e2e.scenarios import scenario
from starlib.database import GuildSetting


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
