"""A-05：生日訊息、人數紀錄、悄悄話轉發與彩蛋在沒有設定時關閉、有設定時照設定動作。

設定（`get_settings()`）在 import 時讀取，所以「有設定」的情境用 `env=` 在子 process 跑；
「沒設定」的情境用預設環境，直接在共用 process 跑。
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import contextmanager
from datetime import UTC, datetime

from e2e.context import Ctx, wait_until
from e2e.fakes import CHANNEL_GENERAL, FRIEND, GUILD_ID, OTHER_CHANNEL, OTHER_GUILD_ID
from e2e.guild_features import set_features
from e2e.scenarios import scenario

KIND = "a05"
EGG_FOOTER = "A05 fake footer"
UNKNOWN_CHANNEL = 9100000000009901
UNKNOWN_USER = 9100000000009902
WHISPER_CHANNEL = CHANNEL_GENERAL
BIRTHDAYS = {
    GUILD_ID: dict(channel_id=CHANNEL_GENERAL, month=10, day=16, hour=8, minute=30, message="A05 birthday main"),
    OTHER_GUILD_ID: dict(channel_id=OTHER_CHANNEL, month=3, day=5, hour=21, minute=45, message="A05 birthday other"),
}


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def warnings(self) -> list[logging.LogRecord]:
        return [r for r in self.records if r.levelno == logging.WARNING]


@contextmanager
def _capture_logs():
    handler = _Records()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def _restart_with_jobs(ctx: Ctx):
    bot = ctx.discord.restart(register_jobs=True)
    wait_until(lambda: bot.scheduler.get_jobs(), "排程登記")
    return bot, {job.id: job for job in bot.scheduler.get_jobs()}


def _run_job(ctx: Ctx, job) -> None:
    """用排程器登記的函式與參數觸發任務，等同到時間執行。"""
    result = job.func(*job.args, **job.kwargs)
    if asyncio.iscoroutine(result):
        asyncio.run_coroutine_threadsafe(result, ctx.discord.bot.loop).result(10)


def _trigger_time(job) -> dict[str, str]:
    fields = {f.name: str(f) for f in job.trigger.fields}
    return {name: fields[name] for name in ("month", "day", "hour", "minute")}


@contextmanager
def _birthdays(ctx: Ctx, rows: dict[int, dict]):
    try:
        for guild_id, row in rows.items():
            set_features(ctx.db, guild_id, birthday_message=row)
        yield
    finally:
        for guild_id in rows:
            set_features(ctx.db, guild_id, birthday_message=[])
        ctx.discord.restart()


def _birthday_jobs(jobs: dict) -> list[str]:
    return sorted(job_id for job_id in jobs if "birthday" in job_id)


# ---- 生日訊息 ----


@scenario(KIND)
def no_birthday_rows_register_no_birthday_job(ctx: Ctx) -> None:
    ctx.step("沒有 birthday_message 列，重新啟動並註冊排程")
    set_features(ctx.db, GUILD_ID, birthday_message=[])
    set_features(ctx.db, OTHER_GUILD_ID, birthday_message=[])
    try:
        _, jobs = _restart_with_jobs(ctx)
        ctx.expect(_birthday_jobs(jobs), [], "沒有設定列時不登記生日任務")
    finally:
        ctx.discord.restart()


@scenario(KIND)
def two_birthday_rows_register_two_jobs_with_own_schedule(ctx: Ctx) -> None:
    ctx.step("兩個伺服器各有一列生日設定，重新啟動並註冊排程")
    with _birthdays(ctx, BIRTHDAYS):
        _, jobs = _restart_with_jobs(ctx)
        birthday_jobs = [job for job_id, job in jobs.items() if "birthday" in job_id]
        ctx.expect(len(birthday_jobs), 2, "每一列各一個生日任務")
        times = sorted(tuple(_trigger_time(job).items()) for job in birthday_jobs)
        expected = sorted(
            (("month", str(r["month"])), ("day", str(r["day"])), ("hour", str(r["hour"])), ("minute", str(r["minute"])))
            for r in BIRTHDAYS.values()
        )
        ctx.expect(times, expected, "各任務使用自己那一列的月日時分")


@scenario(KIND)
def birthday_job_sends_its_own_message_to_its_own_channel(ctx: Ctx) -> None:
    ctx.step("觸發兩個生日任務")
    with _birthdays(ctx, BIRTHDAYS), ctx.discord.message_scope():
        _, jobs = _restart_with_jobs(ctx)
        by_message: dict[str, list] = {}
        for job_id, job in jobs.items():
            if "birthday" not in job_id:
                continue
            first = len(ctx.discord.sent_messages())
            _run_job(ctx, job)
            for call in ctx.discord.sent_messages()[first:]:
                by_message.setdefault(call.path.split("/")[2], []).append(call.body.get("content"))
        ctx.expect(
            {channel: [text for text in texts] for channel, texts in by_message.items()},
            {
                str(CHANNEL_GENERAL): [BIRTHDAYS[GUILD_ID]["message"]],
                str(OTHER_CHANNEL): [BIRTHDAYS[OTHER_GUILD_ID]["message"]],
            },
            "每個頻道只收到自己那一列的文案",
        )


@scenario(KIND)
def birthday_job_with_missing_channel_warns_and_does_not_raise(ctx: Ctx) -> None:
    ctx.step("設定列的頻道不存在時觸發生日任務")
    row = {**BIRTHDAYS[GUILD_ID], "channel_id": UNKNOWN_CHANNEL}
    with _birthdays(ctx, {GUILD_ID: row}), ctx.discord.message_scope():
        _, jobs = _restart_with_jobs(ctx)
        birthday_jobs = [job for job_id, job in jobs.items() if "birthday" in job_id]
        ctx.expect(len(birthday_jobs), 1, "設定列對應一個生日任務")
        [job] = birthday_jobs
        first = len(ctx.discord.sent_messages())
        with _capture_logs() as logs:
            _run_job(ctx, job)
        ctx.expect(len(logs.warnings) >= 1, True, "記錄 warning")
        ctx.expect(len(ctx.discord.sent_messages()) - first, 0, "沒有發出任何訊息")


# ---- 每日人數紀錄 ----

COUNT_JOB = "record_users_count"


@scenario(KIND)
def user_count_recording_off_by_default_registers_no_job(ctx: Ctx) -> None:
    ctx.step("預設環境重新啟動並註冊排程")
    try:
        _, jobs = _restart_with_jobs(ctx)
        ctx.expect(COUNT_JOB in jobs, False, "USER_COUNT_RECORDING 預設關閉時沒有人數紀錄任務")
    finally:
        ctx.discord.restart()


@scenario(KIND, env={"USER_COUNT_RECORDING": "true"})
def user_count_recording_on_registers_job_regardless_of_bot_account(ctx: Ctx) -> None:
    ctx.step("USER_COUNT_RECORDING=true，bot 帳號是任意測試帳號")
    _, jobs = _restart_with_jobs(ctx)
    ctx.expect(COUNT_JOB in jobs, True, "有人數紀錄任務")


# ---- 悄悄話轉發 ----


def _whisper(ctx: Ctx) -> None:
    from starlib.messaging import Delivery
    from starlib.messaging.events.twitch_activity import TwitchWhisperEvent

    cog = next(c for c in ctx.discord.bot.cogs.values() if hasattr(c, "on_whisper"))
    event = TwitchWhisperEvent(occurred_at=datetime.now(UTC), user_name="a05_whisperer", message="A05 whisper text")
    asyncio.run_coroutine_threadsafe(cog.on_whisper(event, Delivery(redelivered=False)), ctx.discord.bot.loop).result(
        10
    )


@scenario(KIND)
def whisper_without_channel_setting_sends_nothing(ctx: Ctx) -> None:
    ctx.step("沒設 TWITCH_WHISPER_CHANNEL_ID 時收到悄悄話事件")
    with ctx.discord.message_scope():
        first = len(ctx.discord.sent_messages())
        _whisper(ctx)
        ctx.expect(len(ctx.discord.sent_messages()) - first, 0, "沒有發出任何 Discord 訊息")


@scenario(KIND, env={"TWITCH_WHISPER_CHANNEL_ID": str(WHISPER_CHANNEL)})
def whisper_with_channel_setting_is_forwarded_there(ctx: Ctx) -> None:
    ctx.step("設了 TWITCH_WHISPER_CHANNEL_ID 時收到悄悄話事件")
    with ctx.discord.message_scope():
        first = len(ctx.discord.sent_messages())
        _whisper(ctx)
        sent = ctx.discord.sent_messages(WHISPER_CHANNEL)[first:]
        ctx.expect(len(sent), 1, "設定的頻道收到一則訊息")
        ctx.expect("A05 whisper text" in str(sent[0].body), True, "訊息含悄悄話內容")


# ---- 彩蛋 ----


def _say_azusa(ctx: Ctx) -> list:
    with ctx.discord.message_scope():
        first = len(ctx.discord.sent_messages())
        ctx.discord.message(GUILD_ID, CHANNEL_GENERAL, FRIEND, "!azusa")
        return ctx.discord.sent_messages()[first:]


@scenario(KIND)
def easter_egg_without_settings_does_not_respond(ctx: Ctx) -> None:
    ctx.step("沒設彩蛋兩個鍵時，頻道內輸入 !azusa")
    errors_before = len(ctx.discord.listener_errors)
    ctx.expect(_say_azusa(ctx), [], "沒有任何回應")
    ctx.expect(ctx.discord.listener_errors[errors_before:], [], "事件監聽器沒有例外")


@scenario(KIND, env={"EASTER_EGG_BOT_ID": str(FRIEND), "EASTER_EGG_FOOTER": EGG_FOOTER})
def easter_egg_with_settings_replies_as_configured_account(ctx: Ctx) -> None:
    ctx.step("設了彩蛋兩個鍵，頻道內輸入 !azusa")
    sent = _say_azusa(ctx)
    ctx.expect(len(sent), 1, "回應一則訊息")
    [embed] = sent[0].body["embeds"]
    ctx.expect(embed["author"]["name"], "Friend", "作者是設定的帳號")
    ctx.expect(embed["footer"]["text"], EGG_FOOTER, "頁尾是設定的文字")
    ctx.expect(re.search(r"</\w+:\d+>", embed["description"]), None, "說明文字沒有寫死的指令連結")


@scenario(KIND, env={"EASTER_EGG_BOT_ID": str(UNKNOWN_USER), "EASTER_EGG_FOOTER": EGG_FOOTER})
def easter_egg_account_not_in_cache_warns_and_does_not_raise(ctx: Ctx) -> None:
    ctx.step("設定的帳號不在 bot 快取，頻道內輸入 !azusa")
    errors_before = len(ctx.discord.listener_errors)
    with _capture_logs() as logs:
        sent = _say_azusa(ctx)
    ctx.expect(sent, [], "沒有任何回應")
    ctx.expect(len(logs.warnings) >= 1, True, "記錄 warning")
    ctx.expect(ctx.discord.listener_errors[errors_before:], [], "事件監聽器沒有例外")
