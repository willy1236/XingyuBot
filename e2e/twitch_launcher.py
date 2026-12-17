"""以本機 Twitch 端點啟動同一個 checkout 的 twitch_main。"""

import runpy
import sys

import httpx
from twitchAPI.chat import Chat
from twitchAPI.eventsub.webhook import EventSubWebhook
from twitchAPI.twitch import Twitch

from tests.runtime.launcher import block_network


def main() -> None:
    port = int(sys.argv[1])
    origin = f"http://127.0.0.1:{port}"
    twitch_init, chat_init, eventsub_init = Twitch.__init__, Chat.__init__, EventSubWebhook.__init__
    start_eventsub = EventSubWebhook.start
    send = httpx.AsyncClient.send

    def init_twitch(self, *args, **kwargs):
        twitch_init(self, *args, **{**kwargs, "base_url": f"{origin}/helix/", "auth_base_url": f"{origin}/oauth2/"})

    def init_chat(self, *args, **kwargs):
        chat_init(self, *args, **{**kwargs, "connection_url": f"ws://127.0.0.1:{port}/irc"})

    def init_eventsub(self, callback_url, _port, twitch, **kwargs):
        eventsub_init(self, callback_url, 0, twitch, **{**kwargs, "host_binding": "127.0.0.1"})

    def start_local_eventsub(self):
        start_eventsub(self)
        # SDK 不提供查詢實際綁定的 port。訂閱用這個 port，才能並行跑不同 worktree。
        hook_port = self._EventSubWebhook__hook_runner.addresses[0][1]
        self.callback_url = f"https://127.0.0.1:{hook_port}"

    async def send_local(self, request, **kwargs):
        if request.url.host in {"api.twitch.tv", "id.twitch.tv"}:
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
            request.headers["host"] = f"127.0.0.1:{port}"
        return await send(self, request, **kwargs)

    block_network()
    Twitch.__init__ = init_twitch
    Chat.__init__ = init_chat
    EventSubWebhook.__init__ = init_eventsub
    EventSubWebhook.start = start_local_eventsub
    httpx.AsyncClient.send = send_local
    sys.argv = ["twitch_main"]
    runpy.run_module("twitch_main", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
