"""A-04 的 Discord 註冊、分隔線與懲戒驗收。"""

from __future__ import annotations

from queue import Queue

from sqlalchemy import select

from e2e.context import Ctx, Failure, wait_until
from e2e.fake_discord import Reply
from e2e.fakes import (
    FRIEND,
    GUILD_ID,
    OTHER_CHANNEL,
    OTHER_CHANNEL_MOD_LOG,
    OTHER_GUILD_ID,
    OTHER_MEMBER,
    OTHER_VOICE_JAIL,
    OWNER_MEMBER_1,
    ROLE_DIVIDER,
    ROLE_JAIL,
)
from e2e.guild_features import set_features
from e2e.scenarios import scenario
from starlib.database import RoleSave, RoleSaveMember

JAIL = "懲戒集中營"
MAIN = {"HAPPYCAMP_GUILD": f"[{OTHER_GUILD_ID}]", "DEBUG_MODE": "false", "DEBUG_GUILDS": "[]"}
JAIL_ROW = {"role_id": ROLE_JAIL, "log_channel_id": OTHER_CHANNEL_MOD_LOG, "jail_channel_id": OTHER_VOICE_JAIL}


def _scopes(ctx: Ctx, name: str) -> set[int | None]:
    return {scope for scope in (None, GUILD_ID, OTHER_GUILD_ID) if name in ctx.discord.registered_commands(scope)}


@scenario("a04", env={**MAIN, "HAPPYCAMP_GUILD": f"[{GUILD_ID}]"})
def jail_is_registered_only_where_configured_after_restart(ctx: Ctx) -> None:
    ctx.step("無設定列時同步全域和兩個伺服器的指令")
    ctx.discord.sync_commands()
    before = _scopes(ctx, JAIL)

    ctx.step("為非主伺服器寫入設定，重啟後同步")
    set_features(ctx.db, OTHER_GUILD_ID, jail_config=JAIL_ROW)
    ctx.discord.restart()
    ctx.discord.sync_commands()
    ctx.expect(
        (before, _scopes(ctx, JAIL)),
        (set(), {OTHER_GUILD_ID}),
        "無設定及重啟讀取設定後，懲戒集中營的註冊範圍",
    )


@scenario("a04", env={**MAIN, "HAPPYCAMP_GUILD": "[]"})
def role_group_is_absent_without_a_main_guild(ctx: Ctx) -> None:
    ctx.step("主伺服器設定留空後同步全域和兩個伺服器的指令")
    ctx.discord.sync_commands()
    ctx.expect(_scopes(ctx, "role"), set(), "/role 的註冊範圍")


def _check_jail(ctx: Ctx, member_id: int, *, in_voice: bool) -> None:
    discord = ctx.discord
    set_features(ctx.db, OTHER_GUILD_ID, jail_config=JAIL_ROW)
    bot = discord.restart()
    discord.sync_commands()

    errors: Queue[str] = Queue()

    async def on_application_command_error(interaction, error) -> None:
        if interaction.command.name == JAIL:
            errors.put(repr(error))

    bot.add_listener(on_application_command_error)
    start = len(discord.requests)
    member_path = f"/guilds/{OTHER_GUILD_ID}/members/{member_id}"
    role_path = f"{member_path}/roles/{ROLE_JAIL}"
    ctx.step(f"對{'已連語音' if in_voice else '未連語音'}的成員執行懲戒")
    try:
        discord.invoke_user_command(
            JAIL, guild_id=OTHER_GUILD_ID, channel_id=OTHER_CHANNEL, invoker_id=OTHER_MEMBER, target_id=member_id
        )

        def outcome() -> str | None:
            if not errors.empty():
                return errors.get_nowait()
            if any(call.method == "DELETE" and call.path == role_path for call in discord.requests[start:]):
                return "completed"
            return None

        ctx.expect(outcome() or wait_until(outcome, "懲戒流程完成或回報錯誤", timeout=25), "completed", "懲戒結果")
        calls = discord.requests[start:]
        ctx.expect(
            [call.method for call in calls if call.path == role_path],
            ["PUT", "DELETE"],
            "指定成員先取得設定的身分組，結束後移除",
        )
        log_posts = [
            call
            for call in calls
            if call.method == "POST" and call.path == f"/channels/{OTHER_CHANNEL_MOD_LOG}/messages"
        ]
        ctx.expect(len(log_posts), 1, "設定的紀錄頻道收到一則警告")
        warning = Reply(content=log_posts[0].body.get("content"), embeds=log_posts[0].body.get("embeds", []))
        ctx.expect(bool(warning.text.strip()), True, "警告包含文字")
        moved = {
            int(call.body["channel_id"]) if call.body["channel_id"] is not None else None
            for call in calls
            if call.method == "PATCH" and call.path == member_path and "channel_id" in call.body
        }
        ctx.expect(moved, {OTHER_VOICE_JAIL} if in_voice else set(), "對指定成員發出的語音移動目的地")
    finally:
        bot.remove_listener(on_application_command_error)


@scenario("a04", env=MAIN)
def jail_moves_voice_member_and_removes_role_at_end(ctx: Ctx) -> None:
    _check_jail(ctx, FRIEND, in_voice=True)


@scenario("a04", env=MAIN)
def jail_handles_member_without_voice_and_removes_role_at_end(ctx: Ctx) -> None:
    _check_jail(ctx, OWNER_MEMBER_1, in_voice=False)


def _check_role_add(ctx: Ctx, *, with_divider: bool) -> None:
    discord = ctx.discord
    set_features(ctx.db, OTHER_GUILD_ID, role_divider={"role_id": ROLE_DIVIDER} if with_divider else [])
    bot = discord.restart()
    discord.sync_commands()

    role_name = "A04 測試身分組"
    observed: Queue[set[tuple[int, str]]] = Queue()

    async def on_message(message) -> None:
        if message.guild.id == OTHER_GUILD_ID and message.author.id == FRIEND and message.content == "A04 身分組驗證":
            observed.put({(role.id, role.name) for role in message.author.roles})

    bot.add_listener(on_message)
    try:
        ctx.step(f"從{'有' if with_divider else '無'}分隔線設定的伺服器執行 /role add")
        reply = discord.invoke_command(
            OTHER_GUILD_ID,
            OTHER_MEMBER,
            "role add",
            {"身分組名": role_name, "要加身份組的用戶": str(FRIEND)},
        )
        if role_name not in reply.text:
            raise Failure(f"/role add 未回覆新增的身分組 {role_name!r}，實際 {reply.text!r}")

        discord.message(OTHER_GUILD_ID, OTHER_CHANNEL, FRIEND, "A04 身分組驗證")
        ctx.expect(observed.empty(), False, "收到成員的新訊息")
        roles = observed.get_nowait()
        ctx.expect(role_name in {name for _, name in roles}, True, "成員取得指令新增的身分組")
        ctx.expect(ROLE_DIVIDER in {role_id for role_id, _ in roles}, with_divider, "成員是否取得設定的分隔線")
    finally:
        bot.remove_listener(on_message)


@scenario("a04", env=MAIN)
def role_add_grants_the_configured_divider(ctx: Ctx) -> None:
    _check_role_add(ctx, with_divider=True)


@scenario("a04", env=MAIN)
def role_add_without_a_setting_grants_only_the_new_role(ctx: Ctx) -> None:
    _check_role_add(ctx, with_divider=False)


def _saved_roles(ctx: Ctx) -> tuple[set[tuple], set[tuple]]:
    with ctx.db.engine.connect() as conn:
        return (set(conn.execute(select(RoleSave)).tuples()), set(conn.execute(select(RoleSaveMember)).tuples()))


@scenario("a04", env=MAIN)
def role_save_and_rsmove_fail_safely_without_divider_and_reject_nonowners(ctx: Ctx) -> None:
    discord = ctx.discord
    discord.sync_commands()
    for command_name in ("role save", "role rsmove"):
        for caller, owner in ((OTHER_MEMBER, False), (OWNER_MEMBER_1, True)):
            ctx.step(f"{'擁有者' if owner else '非擁有者'}執行 /{command_name}")
            before = _saved_roles(ctx)
            start = len(discord.requests)
            reply = discord.invoke_command(OTHER_GUILD_ID, caller, command_name)
            indicators = ("錯誤", "失敗", "找不到") if owner else ("擁有者",)
            if not any(indicator in reply.text for indicator in indicators):
                raise Failure(f"/{command_name} 應回覆{'失敗' if owner else '權限拒絕'}，實際 {reply.text!r}")
            writes = [
                (call.method, call.path)
                for call in discord.requests[start:]
                if call.path.startswith("/guilds/") and call.method in {"POST", "PUT", "PATCH", "DELETE"}
            ]
            ctx.expect(writes, [], "沒有送出 Discord 伺服器資源寫入")
            ctx.expect(_saved_roles(ctx), before, "儲存的身分組和成員資料未變動")
