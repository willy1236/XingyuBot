"""EventSub 經真實 Twitch webhook、Redis 與 bot 送出通知。"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from redis import Redis
from sqlalchemy import delete
from sqlmodel import Session

from e2e.context import Ctx, wait_until
from e2e.fake_twitch import LIVE_STARTED_AT, LIVE_TITLE, Chatter
from e2e.fakes import CHANNEL_ANNOUNCE, CHANNEL_GENERAL, GUILD_ID
from e2e.scenarios import scenario
from starlib.database import CommunityCache, NotifyCommunity, NotifyCommunityType, PlatformType, TwitchBotJoinChannel
from starlib.messaging.bus import DEFAULT_KEY_PREFIX
from starlib.messaging.events.twitch_stream import TwitchStreamOnlineEvent

LIVE = Chatter(920000121, "e2e_live", "broadcaster")
INVALID = Chatter(920000122, "e2e_invalid", "broadcaster")
RAID = Chatter(920000123, "e2e_raid", "broadcaster")
EVENT_CHANNELS = (LIVE, INVALID, RAID)
TOPICS = {LIVE.id: "stream.online", INVALID.id: "stream.online", RAID.id: "channel.raid"}
RAID_TEMPLATE = "E2E Raid：{user} 帶了 {viewers} 位觀眾到 {channel}"
STREAM = f"{DEFAULT_KEY_PREFIX}:events:{TwitchStreamOnlineEvent.event_type}"
NOTIFY_TYPE = NotifyCommunityType.TwitchLive


def _online(channel: Chatter) -> dict:
    return {
        "id": f"{channel.id}01",
        "broadcaster_user_id": str(channel.id),
        "broadcaster_user_login": channel.login,
        "broadcaster_user_name": channel.login,
        "type": "live",
        "started_at": LIVE_STARTED_AT.isoformat(),
    }


@contextmanager
def _discord_notify(ctx: Ctx, channel: Chatter) -> Iterator[None]:
    with Session(ctx.db.engine) as session:
        row = session.get(TwitchBotJoinChannel, channel.id)
        assert row is not None
        row.action_channel_id = CHANNEL_GENERAL
        session.add(
            NotifyCommunity(
                notify_type=NOTIFY_TYPE,
                community_id=str(channel.id),
                community_type=PlatformType.from_notify(NOTIFY_TYPE),
                guild_id=GUILD_ID,
                channel_id=CHANNEL_ANNOUNCE,
            )
        )
        session.commit()
    try:
        with ctx.discord.message_scope():
            yield
    finally:
        with Session(ctx.db.engine) as session:
            row = session.get(TwitchBotJoinChannel, channel.id)
            assert row is not None
            row.action_channel_id = None
            for model in (NotifyCommunity, CommunityCache):
                session.execute(
                    delete(model).where(model.notify_type == NOTIFY_TYPE, model.community_id == str(channel.id))
                )
            session.commit()


def _last_entry(redis: Redis) -> str:
    entries = redis.xrevrange(STREAM, count=1)
    return entries[0][0] if entries else "0-0"


def _next_discord_ack(redis: Redis, after: str) -> str:
    entries = wait_until(lambda: redis.xrange(STREAM, min=f"({after}"), "開台事件寫入 Redis", timeout=10)
    [entry] = entries
    entry_id = entry[0]
    wait_until(
        lambda: any(
            group["name"] == "discord" and group["last-delivered-id"] == entry_id and group["pending"] == 0
            for group in redis.xinfo_groups(STREAM)
        ),
        "Discord 處理及確認開台事件",
        timeout=10,
    )
    return entry_id


@scenario("twitch", requires_redis=True)
def eventsub_stream_online(ctx: Ctx) -> None:
    twitch, redis = ctx.twitch, ctx.redis
    assert twitch is not None and redis is not None
    with _discord_notify(ctx, LIVE):
        announce_mark = len(ctx.discord.sent_messages(CHANNEL_ANNOUNCE))
        action_mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
        previous = _last_entry(redis)
        event, message_id = _online(LIVE), str(uuid4())

        ctx.step("簽章開台事件經 Redis 送到 Discord")
        ctx.expect(
            twitch.eventsub.deliver(LIVE.id, "stream.online", event, message_id=message_id), 200, "開台 webhook 回應"
        )
        first_id = _next_discord_ack(redis, previous)
        notices = ctx.discord.sent_messages(CHANNEL_ANNOUNCE)[announce_mark:]
        ctx.expect(len(notices), 1, "Discord 開台推播數")
        embed = notices[0].body["embeds"][0]
        ctx.expect(
            (embed["title"], embed["author"]["name"]), (LIVE_TITLE, f"{LIVE.login} 開台啦！"), "Discord 開台推播內容"
        )
        with Session(ctx.db.engine) as session:
            claim = session.get(CommunityCache, (NOTIFY_TYPE, str(LIVE.id)))
            ctx.expect(claim.value if claim else None, LIVE_STARTED_AT, "開台推播搶佔紀錄")

        ctx.step("重送同一 webhook message ID 時不發布第二個事件或通知")
        ctx.expect(
            twitch.eventsub.deliver(LIVE.id, "stream.online", event, message_id=message_id), 200, "重送 webhook 回應"
        )
        ctx.expect(redis.xread({STREAM: first_id}, block=900, count=1), [], "重送 webhook 不再發布 Redis 事件")
        ctx.expect(len(ctx.discord.sent_messages(CHANNEL_GENERAL)[action_mark:]), 1, "重送 webhook 不再通知動作頻道")

        ctx.step("同一場直播收到另一個有效 webhook，仍只推播一次")
        ctx.expect(twitch.eventsub.deliver(LIVE.id, "stream.online", event), 200, "同一場直播的新 webhook 回應")
        _next_discord_ack(redis, first_id)
        ctx.expect(len(ctx.discord.sent_messages(CHANNEL_ANNOUNCE)[announce_mark:]), 1, "同一場開台只推播一次")


@scenario("twitch", requires_redis=True)
def eventsub_invalid_signature(ctx: Ctx) -> None:
    twitch, redis = ctx.twitch, ctx.redis
    assert twitch is not None and redis is not None
    with _discord_notify(ctx, INVALID):
        mark = len(ctx.discord.sent_messages())
        previous = _last_entry(redis)
        ctx.step("向已驗證的 EventSub 訂閱送出錯誤簽章")
        status = twitch.eventsub.deliver(INVALID.id, "stream.online", _online(INVALID), valid=False)
        ctx.expect(status, 403, "錯誤簽章必須回 HTTP 403")
        ctx.expect(redis.xread({STREAM: previous}, block=900, count=1), [], "錯誤簽章不發布 Redis 事件")
        ctx.expect(ctx.discord.sent_messages()[mark:], [], "錯誤簽章不發送 Discord 通知")
        ctx.expect(twitch.chat_messages(INVALID), [], "錯誤簽章不發送聊天室訊息")
        with Session(ctx.db.engine) as session:
            ctx.expect(session.get(CommunityCache, (NOTIFY_TYPE, str(INVALID.id))), None, "錯誤簽章不寫入搶佔紀錄")


@scenario("twitch", requires_redis=True)
def eventsub_raid_chat(ctx: Ctx) -> None:
    twitch = ctx.twitch
    assert twitch is not None
    event = {
        "from_broadcaster_user_id": "920000124",
        "from_broadcaster_user_login": "e2e_raider",
        "from_broadcaster_user_name": "E2E Raider",
        "to_broadcaster_user_id": str(RAID.id),
        "to_broadcaster_user_login": RAID.login,
        "to_broadcaster_user_name": RAID.login,
        "viewers": 12,
    }
    ctx.step("以簽章 raid 事件觸發聊天室回應")
    ctx.expect(twitch.eventsub.deliver(RAID.id, "channel.raid", event), 200, "raid webhook 回應")
    messages = wait_until(lambda: twitch.chat_messages(RAID), "raid 聊天室回應")
    ctx.expect(messages, [f"E2E Raid：E2E Raider 帶了 12 位觀眾到 {RAID.login}"], "raid 聊天室回應內容")
