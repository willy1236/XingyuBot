"""twitchAPI 的相容性修補。"""

import datetime

from twitchAPI.eventsub import webhook


class _Datetime(datetime.datetime):
    @classmethod
    def utcnow(cls) -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


class _DatetimeModule:
    datetime = _Datetime

    def __getattr__(self, name: str):
        return getattr(datetime, name)


def patch_eventsub_utcnow() -> None:
    """讓 EventSubWebhook 的訂閱確認迴圈不再呼叫已棄用的 utcnow()。

    迴圈每 10ms 呼叫一次，會洗版 journal。啟動時的 ignore filter 擋不住：第三方套件
    （mwclient）import 時會在它前面插入 always。這裡換掉 webhook 模組看到的 datetime，
    不再呼叫已棄用的函式，結果不受 filter 順序影響。上游不再呼叫 utcnow() 後可移除。
    """
    webhook.datetime = _DatetimeModule()
