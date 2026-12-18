"""A-05：Twitch bot 收到悄悄話，經 Redis 轉發到 TWITCH_WHISPER_CHANNEL_ID 設定的 Discord 頻道。

與 `scheduled_features_a05.py` 的直接呼叫不同，這裡走完整條接線：假 IRC → twitch_main → Redis → Discord。
設定在 import 時讀取，所以用 `env=` 在子 process 跑，並在情境內自己啟動 Twitch bot。
"""

from e2e.context import Ctx, wait_until
from e2e.fake_twitch import Chatter
from e2e.fakes import CHANNEL_GENERAL
from e2e.scenarios import scenario
from e2e.twitch import chat_bot

JOINED = Chatter(920000131, "e2e_whisper_room", "broadcaster")
WHISPERER = Chatter(920000132, "a05_whisperer")
TEXT = "A05 whisper over redis"


@scenario("a05", requires_redis=True, env={"TWITCH_WHISPER_CHANNEL_ID": str(CHANNEL_GENERAL)})
def whisper_reaches_configured_channel_through_redis(ctx: Ctx) -> None:
    ctx.step("Twitch bot 收到悄悄話，經 Redis 轉發到設定的 Discord 頻道")
    with chat_bot(ctx.db, (JOINED,), (), {}) as twitch, ctx.discord.message_scope():
        mark = len(ctx.discord.sent_messages(CHANNEL_GENERAL))
        twitch.whisper(TEXT, user=WHISPERER)
        sent = wait_until(lambda: ctx.discord.sent_messages(CHANNEL_GENERAL)[mark:], "悄悄話轉發到 Discord", timeout=10)
        ctx.expect(len(sent), 1, "設定的頻道收到一則訊息")
        [embed] = sent[0].body["embeds"]
        ctx.expect((embed["author"]["name"], embed["description"]), (WHISPERER.login, TEXT), "訊息含發送者與悄悄話內容")
