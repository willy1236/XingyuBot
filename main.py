# ruff: disable[E402]
import atexit
import logging
import time

from bootstrap import setup_runtime

setup_runtime("main")


from starlib.settings import get_settings

log = logging.getLogger(__name__)
log.setLevel(logging.DEBUG)

from starlib import runtime, sclient
from starlib.messaging import get_bus

# ruff: enable[E402]


def run_discord_bot(rt: runtime.Runtime):
    # starDiscord 在 import 時讀設定；設定格式錯誤要先由 runtime.init() 回報，所以不在模組層級 import
    from starDiscord import DiscordBot

    sclient.sqldb.init_cache()
    log.debug("Discord Bot start running...")
    bot = DiscordBot(get_settings().BOT_CODE, rt)
    sclient.bot = bot
    bot.load_all_extensions()

    try:
        bot.run()
    except Exception as e:
        # 正常關閉（signal、KeyboardInterrupt）時 run() 會直接返回；走到這裡的都是啟動或執行失敗，要讓 systemd 重啟
        runtime.abort(f"Discord bot 執行失敗：{type(e).__name__}: {' '.join(str(e).split())}", e)
    finally:
        # bot.run() 收到 SIGINT/SIGTERM 只會關閉 Discord，背景 thread 要另外停止，否則程式會卡在 join
        log.info(">> stopping background threads <<")
        sclient.stop_threads()
        get_bus().close()  # 正常情況 DiscordBot.close() 已關過（冪等）；這裡兜底啟動失敗等沒走到 close 的路徑


def run_website(rt: runtime.Runtime):
    from starServer.bot_website import WebsiteThread

    log.debug("website start running...")
    try:
        server = WebsiteThread(rt)
        sclient.website_thread = server
        server.start()
        log.info(">> website: online <<")
    except Exception:
        log.exception(">> website: offline <<")
    time.sleep(1)


def cleanup_on_exit() -> None:
    """在程式結束時釋放全域資源。"""
    if not runtime.is_initialized():
        return

    try:
        sclient.sqldb.shutdown()
    except Exception:
        log.exception(">> shutdown cleanup failed <<")


def main():
    rt = runtime.init(runtime.Entry.DISCORD)
    if get_settings().API_WEBSITE:
        run_website(rt)

    run_discord_bot(rt)


if __name__ == "__main__":
    atexit.register(cleanup_on_exit)
    main()
