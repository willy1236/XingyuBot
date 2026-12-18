"""A-03 的 Discord gateway、REST 與資料庫驗收。"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from e2e.context import Ctx
from e2e.fakes import (
    BOT_ID,
    CHANNEL_GENERAL,
    FRIEND,
    GUILD_ID,
    OTHER_CHANNEL,
    OTHER_GUILD_ID,
    OWNER_MEMBER_1,
    ROLE_KEYWORD_EXEMPT,
    ROLE_KEYWORD_STRICT,
    ROLE_MEMBER,
    ROLE_NICKNAME,
    ROLE_TICKET_MANAGER,
)
from e2e.guild_features import set_features
from e2e.scenarios import scenario
from starlib.database import DiscordUser

MAIN_WORD = "貢丸"
SECONDARY_WORD = "Orchid"
STRICT_WORD = "TestStrict"
MAIN_RULES = {
    "pattern": MAIN_WORD,
    "strict_pattern": f"{MAIN_WORD}|{STRICT_WORD}",
    "warning_text": "請遵守測試伺服器的關鍵字規則",
    "timeout_reason": "觸發測試伺服器關鍵字",
}
SECONDARY_RULES = {
    "pattern": SECONDARY_WORD,
    "strict_pattern": SECONDARY_WORD,
    "warning_text": "請遵守另一個測試伺服器的關鍵字規則",
    "timeout_reason": "觸發另一個測試伺服器關鍵字",
}


@contextmanager
def keyword_rules(ctx: Ctx, *guilds: int):
    try:
        for guild_id in guilds:
            if guild_id == OTHER_GUILD_ID:
                set_features(
                    ctx.db,
                    guild_id,
                    keyword_guard=MAIN_RULES,
                    keyword_guard_role=[
                        {"role_id": ROLE_KEYWORD_EXEMPT, "mode": "exempt"},
                        {"role_id": ROLE_KEYWORD_STRICT, "mode": "strict"},
                    ],
                )
            else:
                set_features(ctx.db, guild_id, keyword_guard=SECONDARY_RULES)
        yield
    finally:
        for guild_id in guilds:
            set_features(ctx.db, guild_id, keyword_guard=[])


def discord_user(ctx: Ctx, user_id: int):
    # 保留整列及不存在的狀態，才能發現未啟用時意外建立一筆空的使用者資料。
    with ctx.db.engine.connect() as conn:
        return conn.execute(select(DiscordUser).where(DiscordUser.discord_id == user_id)).one_or_none()


def violation_count(ctx: Ctx, user_id: int) -> int:
    row = discord_user(ctx, user_id)
    return (row.meatball_times or 0) if row is not None else 0


def expect_unpunished(ctx: Ctx, guild_id: int, channel_id: int, user_id: int, message: str) -> None:
    before = discord_user(ctx, user_id)
    first = len(ctx.discord.requests)
    message_id = ctx.discord.message(guild_id, channel_id, user_id, message)
    member_path = f"/guilds/{guild_id}/members/{user_id}"
    messages_path = f"/channels/{channel_id}/messages"
    effects = [
        (call.method, call.path)
        for call in ctx.discord.requests[first:]
        if (call.method in {"PATCH", "PUT", "DELETE"} and call.path.startswith(member_path))
        or (call.method == "DELETE" and call.path == f"{messages_path}/{message_id}")
        or (call.method == "POST" and call.path in {messages_path, f"{messages_path}/bulk-delete"})
    ]
    ctx.expect(effects, [], "未禁言、刪訊息、改身分組或送警告")
    ctx.expect(discord_user(ctx, user_id), before, "該成員的違規計數與資料列維持原樣")


def expect_penalty(ctx: Ctx, guild_id: int, channel_id: int, message: str, rules: dict[str, str]) -> None:
    count = violation_count(ctx, FRIEND)
    first = len(ctx.discord.requests)
    started = datetime.now(UTC)
    ctx.discord.message(guild_id, channel_id, FRIEND, message)
    finished = datetime.now(UTC)
    requests = ctx.discord.requests[first:]
    timeouts = [
        (call.path, call.body["communication_disabled_until"])
        for call in requests
        if call.method == "PATCH" and "communication_disabled_until" in (call.body or {})
    ]
    ctx.expect([path for path, _ in timeouts], [f"/guilds/{guild_id}/members/{FRIEND}"], "只禁言觸發規則的成員")
    until = datetime.fromisoformat(timeouts[0][1])
    duration = timedelta(seconds=60)
    ctx.expect(started + duration <= until <= finished + duration, True, f"禁言 60 秒，實際截止 {until}")
    warnings = [
        call
        for call in requests
        if call.method == "POST" and call.path.startswith("/channels/") and call.path.endswith("/messages")
    ]
    ctx.expect(
        [(call.path, call.body.get("content")) for call in warnings],
        [(f"/channels/{channel_id}/messages", f"<@{FRIEND}> {rules['warning_text']}")],
        "警告送到原頻道並提及成員",
    )
    reason = rules["timeout_reason"]
    ctx.expect(
        any(reason in str(embed) for embed in warnings[0].body.get("embeds", [])),
        True,
        f"警告卡片顯示設定的禁言原因 {reason!r}",
    )
    ctx.expect(violation_count(ctx, FRIEND), count + 1, "違規計數加一")


@scenario("a03")
def ordinary_member_in_configured_secondary_guild(ctx: Ctx) -> None:
    ctx.step("非主伺服器的一般成員觸發該伺服器規則")
    with keyword_rules(ctx, GUILD_ID):
        expect_penalty(ctx, GUILD_ID, CHANNEL_GENERAL, SECONDARY_WORD, SECONDARY_RULES)


@scenario("a03")
def exempt_member_is_not_punished(ctx: Ctx) -> None:
    with keyword_rules(ctx, OTHER_GUILD_ID):
        ctx.step("豁免成員發出符合一般規則的同一句訊息")
        ctx.discord.update_member(OTHER_GUILD_ID, FRIEND, roles=[ROLE_KEYWORD_EXEMPT])
        try:
            expect_unpunished(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, FRIEND, MAIN_WORD)
        finally:
            ctx.discord.update_member(OTHER_GUILD_ID, FRIEND, roles=[])


@scenario("a03")
def only_strict_members_are_punished_for_strict_only_match(ctx: Ctx) -> None:
    with keyword_rules(ctx, OTHER_GUILD_ID):
        ctx.step("一般成員發出只符合嚴格規則的訊息")
        expect_unpunished(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, FRIEND, STRICT_WORD)
        ctx.step("嚴格身分組成員發出同一句訊息")
        ctx.discord.update_member(OTHER_GUILD_ID, FRIEND, roles=[ROLE_KEYWORD_STRICT])
        try:
            expect_penalty(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, STRICT_WORD, MAIN_RULES)
        finally:
            ctx.discord.update_member(OTHER_GUILD_ID, FRIEND, roles=[])


@scenario("a03")
def bot_owner_and_bot_are_not_punished(ctx: Ctx) -> None:
    with keyword_rules(ctx, OTHER_GUILD_ID):
        for user_id, actor in ((OWNER_MEMBER_1, "bot 擁有者"), (BOT_ID, "bot")):
            ctx.step(f"{actor} 發出符合一般規則的訊息")
            expect_unpunished(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, user_id, MAIN_WORD)


@scenario("a03")
def unconfigured_main_guild_is_untouched(ctx: Ctx) -> None:
    with keyword_rules(ctx, GUILD_ID):
        ctx.step("主伺服器未啟用，既有預設禁語和另一個伺服器的禁語都不應觸發")
        expect_unpunished(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, FRIEND, f"{MAIN_WORD} {SECONDARY_WORD}")


@scenario("a03")
def guilds_use_separate_rules_and_share_member_count(ctx: Ctx) -> None:
    with keyword_rules(ctx, GUILD_ID, OTHER_GUILD_ID):
        count = violation_count(ctx, FRIEND)
        ctx.step("各伺服器都忽略另一個伺服器的禁語")
        expect_unpunished(ctx, GUILD_ID, CHANNEL_GENERAL, FRIEND, MAIN_WORD)
        expect_unpunished(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, FRIEND, SECONDARY_WORD)
        ctx.step("同一成員在兩個伺服器分別觸發各自規則")
        expect_penalty(ctx, OTHER_GUILD_ID, OTHER_CHANNEL, MAIN_WORD, MAIN_RULES)
        expect_penalty(ctx, GUILD_ID, CHANNEL_GENERAL, SECONDARY_WORD, SECONDARY_RULES)
        ctx.expect(violation_count(ctx, FRIEND) - count, 2, "同一人的跨伺服器合計增量")


def nickname_role_writes(ctx: Ctx, guild_id: int, nick: str, roles: set[int]):
    first = len(ctx.discord.requests)
    ctx.discord.update_member(guild_id, FRIEND, nick=nick, roles=sorted(roles))
    member_path = f"/guilds/{guild_id}/members/{FRIEND}"
    return [
        call
        for call in ctx.discord.requests[first:]
        if (call.method in {"PUT", "DELETE"} and call.path.startswith(f"{member_path}/roles/"))
        or (call.method == "PATCH" and call.path == member_path and "roles" in (call.body or {}))
    ]


def expect_nickname_roles(ctx: Ctx, nick: str, before: set[int], expected: set[int]) -> None:
    roles = before.copy()
    for call in nickname_role_writes(ctx, GUILD_ID, nick, before):
        if call.method == "PATCH":
            roles = {int(role) for role in call.body["roles"]}
        else:
            role = int(call.path.rsplit("/", 1)[-1])
            if call.method == "PUT":
                roles.add(role)
            else:
                roles.discard(role)
    ctx.expect(roles, expected, "暱稱事件後的身分組集合")


@scenario("a03")
def configured_secondary_guild_adds_and_removes_nickname_role(ctx: Ctx) -> None:
    set_features(ctx.db, GUILD_ID, nickname_role={"pattern": "A03Nick", "role_id": ROLE_MEMBER})
    try:
        retained_roles = {ROLE_TICKET_MANAGER}
        granted_roles = {ROLE_TICKET_MANAGER, ROLE_MEMBER}
        ctx.step("非主伺服器的成員改成符合規則的暱稱")
        expect_nickname_roles(ctx, "Club A03Nick Guest", retained_roles, granted_roles)
        ctx.step("成員改回不符合規則的暱稱")
        expect_nickname_roles(ctx, "Guest", granted_roles, retained_roles)
    finally:
        set_features(ctx.db, GUILD_ID, nickname_role=[])
        ctx.discord.update_member(GUILD_ID, FRIEND, nick=None, roles=[])


@scenario("a03")
def unconfigured_guild_leaves_nickname_roles_alone(ctx: Ctx) -> None:
    set_features(ctx.db, OTHER_GUILD_ID, nickname_role={"pattern": "A03Nick", "role_id": ROLE_NICKNAME})
    try:
        ctx.step("未設定的伺服器收到符合另一個伺服器規則的暱稱")
        writes = nickname_role_writes(ctx, GUILD_ID, "Club A03Nick Guest", {ROLE_TICKET_MANAGER})
        ctx.expect(writes, [], "沒有送出任何身分組異動請求")
    finally:
        set_features(ctx.db, OTHER_GUILD_ID, nickname_role=[])
        ctx.discord.update_member(GUILD_ID, FRIEND, nick=None, roles=[])


@scenario("a03")
def long_matching_message_is_processed(ctx: Ctx) -> None:
    ctx.step("接近 Discord 訊息長度上限的文字仍可在 5 秒內處理")
    pattern = r"Meat(?:\S*|\s*)*ball"
    rules = {**SECONDARY_RULES, "pattern": pattern, "strict_pattern": pattern}
    set_features(ctx.db, GUILD_ID, keyword_guard=rules)
    try:
        started = datetime.now(UTC)
        expect_penalty(ctx, GUILD_ID, CHANNEL_GENERAL, "x" * 1990 + " Meatball", rules)
        ctx.expect(datetime.now(UTC) - started < timedelta(seconds=5), True, "長訊息沒有明顯卡頓")
    finally:
        set_features(ctx.db, GUILD_ID, keyword_guard=[])
