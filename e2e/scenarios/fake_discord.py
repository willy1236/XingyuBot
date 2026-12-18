"""E-01：從 bot 的指令、事件監聽器與假 Discord REST 紀錄驗證 E2E 基建。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from queue import Queue
from tempfile import gettempdir
from uuid import uuid4

import discord

from e2e.context import Ctx
from e2e.fake_discord import Reply
from e2e.fakes import (
    CHANNEL_GENERAL,
    FIRST_USE,
    FRIEND,
    GUILD_ID,
    OTHER_GUILD_ID,
    ROLE_MEMBER,
    ROLE_TICKET_MANAGER,
    TICKET_MANAGER,
    default_guilds,
)
from e2e.scenarios import scenario


@scenario("fake_discord")
def new_scenario_module_is_discovered_and_run(ctx: Ctx) -> None:
    ctx.step("在獨立的情境目錄加入新檔並執行 load_all() 找到的情境")
    root = Path(__file__).resolve().parents[2]
    checkout = Path(gettempdir()) / f"e01-discovery-{uuid4().hex}"
    # Windows 的 tempfile 會設私有 ACL，讓受限的 runner 無法存取新目錄。
    checkout.mkdir()
    try:
        shutil.copytree(root / "e2e", checkout / "e2e", ignore=shutil.ignore_patterns("__pycache__"))
        probe = checkout / "e2e" / "scenarios" / "e01_discovery_probe.py"
        probe.write_text(
            "from e2e.scenarios import scenario\n\n"
            '@scenario("probe")\n'
            "def new_module(ctx):\n"
            '    print("E01_PROBE_RAN")\n',
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from e2e.scenarios import load_all\n"
                "for entry in load_all():\n"
                "    if entry.name == 'probe/new_module':\n"
                "        entry.run(None)\n",
                str(checkout),
            ],
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(root), "PYTHONUTF8": "1"},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    finally:
        shutil.rmtree(checkout)
    ctx.expect(result.returncode, 0, f"情境載入程序結束碼，stderr={result.stderr}")
    ctx.expect("E01_PROBE_RAN" in result.stdout.splitlines(), True, "未登記的新情境有執行")


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def sync_lists_global_and_guild_commands_separately(ctx: Ctx) -> None:
    ctx.step("同步後檢查全域、主伺服器與另一個伺服器的指令名稱")
    sync = getattr(ctx.discord, "sync_commands", None)
    registered = getattr(ctx.discord, "registered_commands", None)
    ctx.expect(callable(sync), True, "FakeDiscord.sync_commands 可呼叫")
    ctx.expect(callable(registered), True, "FakeDiscord.registered_commands 可呼叫")
    sync()

    known = {"poll", "role"}
    for scope, expected in ((None, {"poll"}), (OTHER_GUILD_ID, {"role"}), (GUILD_ID, set())):
        names = registered(scope)
        ctx.expect(isinstance(names, frozenset), True, f"範圍 {scope} 回傳 frozenset")
        ctx.expect(names & known, expected, f"範圍 {scope} 註冊的 poll 與 role 指令")


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def user_command_delivers_target_and_captures_reply(ctx: Ctx) -> None:
    ctx.step("從使用者右鍵指令讀回指令類型、執行者與目標")

    async def register() -> None:
        @ctx.bot.user_command(name="E01 User Probe")
        async def probe(command_ctx: discord.ApplicationContext, target: discord.Member) -> None:
            data = command_ctx.interaction.data
            await command_ctx.respond(f"{data.get('type')} {command_ctx.author.id} {data.get('target_id')} {target.id}")

    ctx.bot.submit(register()).result(timeout=5)
    invoke = getattr(ctx.discord, "invoke_user_command", None)
    ctx.expect(callable(invoke), True, "FakeDiscord.invoke_user_command 可呼叫")
    reply = invoke(
        "E01 User Probe", guild_id=GUILD_ID, channel_id=CHANNEL_GENERAL, invoker_id=FIRST_USE, target_id=FRIEND
    )
    ctx.expect(isinstance(reply, Reply), True, "使用者右鍵指令的回覆型別")
    ctx.expect(reply.text, f"2 {FIRST_USE} {FRIEND} {FRIEND}", "使用者右鍵指令的類型、執行者、目標 ID 與解析的目標")


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def guild_voice_state_is_visible_and_move_is_recorded(ctx: Ctx) -> None:
    ctx.step("讀取語音成員的起始頻道並移動到另一個語音頻道")
    main = next(guild for guild in default_guilds() if guild.id == OTHER_GUILD_ID)
    voice_rooms = {channel.id for channel in main.channels if channel.type == 2}
    occupants = [member for member in main.members if not member.bot and getattr(member, "voice_channel_id", None)]
    ctx.expect(bool(occupants), True, "主伺服器有初始語音狀態的成員")
    ctx.expect(len(voice_rooms) >= 2, True, "主伺服器有兩個可用語音頻道")
    occupant = occupants[0]
    start = occupant.voice_channel_id
    ctx.expect(start in voice_rooms, True, "成員初始語音頻道屬於主伺服器")
    destination = min(voice_rooms - {start})

    async def move() -> int | None:
        guild = ctx.bot.get_guild(main.id)
        member = guild.get_member(occupant.id)
        current = member.voice.channel if member.voice else None
        if current is not None:
            await member.move_to(guild.get_channel(destination))
        return current.id if current is not None else None

    first = len(ctx.discord.requests)
    ctx.expect(ctx.bot.submit(move()).result(timeout=5), start, "bot 收到的成員初始語音頻道")
    moved_to = [
        call.body.get("channel_id")
        for call in ctx.discord.requests[first:]
        if call.method == "PATCH" and call.path == f"/guilds/{main.id}/members/{occupant.id}"
    ]
    ctx.expect(
        [int(channel_id) if channel_id is not None else None for channel_id in moved_to],
        [destination],
        "移動 REST 紀錄",
    )


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def nickname_update_delivers_before_and_after_to_listener(ctx: Ctx) -> None:
    ctx.step("改暱稱後立即讀取 bot 收到的 before 和 after")
    update = getattr(ctx.discord, "update_member", None)
    ctx.expect(callable(update), True, "FakeDiscord.update_member 可呼叫")
    observed: Queue[tuple[str | None, str | None]] = Queue()

    async def on_member_update(before: discord.Member, after: discord.Member) -> None:
        if after.guild.id == GUILD_ID and after.id == FRIEND:
            observed.put((before.nick, after.nick))

    ctx.bot.add_listener(on_member_update)
    update(GUILD_ID, FRIEND, nick="E01 Test Nick")
    ctx.expect(
        observed.get_nowait() if not observed.empty() else None, (None, "E01 Test Nick"), "更新回傳時監聽器觀察到的暱稱"
    )


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def updated_roles_survive_the_next_message_and_restart(ctx: Ctx) -> None:
    roles_to_check = {ROLE_MEMBER, ROLE_TICKET_MANAGER}

    def message_roles(bot, content: str) -> set[int] | None:
        observed: Queue[set[int]] = Queue()

        async def on_message(message: discord.Message) -> None:
            if message.author.id == TICKET_MANAGER and message.content == content:
                observed.put({role.id for role in message.author.roles} & roles_to_check)

        bot.add_listener(on_message)
        try:
            ctx.discord.message(GUILD_ID, CHANNEL_GENERAL, TICKET_MANAGER, content)
            return observed.get_nowait() if not observed.empty() else None
        finally:
            bot.remove_listener(on_message)

    ctx.step("更新前的訊息帶原有身分組")
    ctx.expect(message_roles(ctx.bot, "E01 before roles"), {ROLE_TICKET_MANAGER}, "原本的身分組")
    ctx.step("更新後的下一則訊息帶變更後的身分組")
    update = getattr(ctx.discord, "update_member", None)
    ctx.expect(callable(update), True, "FakeDiscord.update_member 可呼叫")
    update(GUILD_ID, TICKET_MANAGER, roles=[ROLE_MEMBER])
    ctx.expect(message_roles(ctx.bot, "E01 after roles"), {ROLE_MEMBER}, "更新後的身分組")

    ctx.step("重啟後的第一則訊息仍帶變更後的身分組")
    restarted = ctx.discord.restart()
    ctx.expect(restarted is ctx.bot, False, "重啟建立新的 bot")
    ctx.expect(message_roles(restarted, "E01 after restart"), {ROLE_MEMBER}, "重啟後的身分組")


@scenario("fake_discord", env={"DEBUG_MODE": "true"})
def dm_command_handler_receives_user_without_guild(ctx: Ctx) -> None:
    ctx.step("私訊執行斜線指令，從處理函式的回覆確認 guild 與作者")

    async def register() -> None:
        @ctx.bot.slash_command(name="e01-dm-probe", description="Read the direct message context")
        async def probe(command_ctx: discord.ApplicationContext) -> None:
            user_only = isinstance(command_ctx.author, discord.User)
            await command_ctx.respond(f"{command_ctx.guild_id!r} {user_only} {command_ctx.author.id}")

    ctx.bot.submit(register()).result(timeout=5)
    invoke = getattr(ctx.discord, "invoke_command", None)
    ctx.expect(callable(invoke), True, "FakeDiscord.invoke_command 可呼叫")
    reply = invoke(guild_id=None, user_id=FIRST_USE, name="e01-dm-probe")
    ctx.expect(reply.text, f"None True {FIRST_USE}", "私訊處理函式看到 guild_id=None 與 Discord 使用者")


@scenario("fake_discord")
def default_fixtures_cover_two_guilds_roles_and_channels(ctx: Ctx) -> None:
    ctx.step("比對 E-01 所需的共用成員、身分組、文字頻道與語音配置")
    guilds = {guild.id: guild for guild in default_guilds()}
    main = guilds[OTHER_GUILD_ID]
    other = guilds[GUILD_ID]
    common_members = {member.id for member in main.members if not member.bot} & {
        member.id for member in other.members if not member.bot
    }
    voice_ids = {channel.id for channel in main.channels if channel.type == 2}
    missing = []
    if not common_members:
        missing.append("跨兩個伺服器的非 bot 成員")
    if len({role_id for role_id, _ in main.roles}) < 5:
        missing.append("主伺服器的五個額外身分組")
    if len({channel.id for channel in main.channels if channel.type == 0}) < 2:
        missing.append("主伺服器的多個文字頻道")
    if len(voice_ids) < 2:
        missing.append("主伺服器的兩個語音頻道")
    if not any(not member.bot and getattr(member, "voice_channel_id", None) in voice_ids for member in main.members):
        missing.append("初始已在主伺服器語音頻道的非 bot 成員")
    ctx.expect(missing, [], "缺少的固定資料")
