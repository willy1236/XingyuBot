"""本機 Twitch Helix、IRC 與執行 twitch_main 的子行程。"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Condition, Thread
from uuid import uuid4

from aiohttp import WSMsgType, web
from twitchAPI.type import AuthScope

from e2e.context import Failure
from e2e.fake_eventsub import FakeEventSub
from e2e.services import ROOT

BOT_ID = 920000110
BOT_LOGIN = "e2e_bot"
CLIENT_ID = "e2e-twitch-bot-client"
BOT_TOKEN = "e2e-twitch-bot-token"
START_TIMEOUT = 40
IO_TIMEOUT = 10
INITIAL_TITLE = "原本的標題"
INITIAL_GAME = "原本的分類"
LIVE_TITLE = "E2E 開台通知"
LIVE_STARTED_AT = datetime(2026, 1, 1, tzinfo=UTC)
CATEGORY = "測試分類"
CATEGORY_ID = "921000003"
_CATEGORIES = {"921000001": INITIAL_GAME, "921000002": f"{CATEGORY}續作", CATEGORY_ID: CATEGORY}


@dataclass(frozen=True)
class Chatter:
    id: int
    login: str
    badge: str = ""


@dataclass(frozen=True)
class HelixCall:
    method: str
    path: str
    query: dict[str, str]
    body: dict | None


def _user(user_id: int, login: str) -> dict:
    return {
        "id": str(user_id),
        "login": login,
        "display_name": login,
        "type": "",
        "broadcaster_type": "",
        "description": "",
        "profile_image_url": "http://127.0.0.1/avatar.png",
        "offline_image_url": "",
        "view_count": 0,
        "created_at": "2026-01-01T00:00:00Z",
    }


def broadcaster_token(channel_id: int) -> str:
    return f"e2e-broadcaster-{channel_id}"


class FakeTwitch:
    def __init__(self, channels: tuple[Chatter, ...], broadcaster_client_id: str, topics: dict[int, str]):
        self._channels = {channel.login: channel for channel in channels}
        self.eventsub = FakeEventSub(topics)
        self._live_ids = {str(channel_id) for channel_id, topic in topics.items() if topic == "stream.online"}
        self._broadcaster_client_id = broadcaster_client_id
        self._stream_info = {str(channel.id): (INITIAL_TITLE, "921000001") for channel in channels}
        self._reject_deletes: set[str] = set()
        self._loop = asyncio.new_event_loop()
        self._condition = Condition()
        self._calls: list[HelixCall] = []
        self._replies: dict[str, str] = {}
        self._chat_messages: dict[str, list[str]] = {channel: [] for channel in self._channels}
        self._logs: deque[str] = deque(maxlen=24)
        self._ws: web.WebSocketResponse | None = None
        self._joined: set[str] = set()
        self._online = False
        self._exited = False

    @property
    def helix_calls(self) -> list[HelixCall]:
        with self._condition:
            return self._calls.copy()

    def send(self, channel: Chatter, text: str, *, user: Chatter, first_message: bool = False) -> str:
        """送出聊天訊息並回傳可配對 IRC reply 的 message ID。"""
        message_id = str(uuid4())
        badge = f"{user.badge}/1" if user.badge else ""
        tags = (
            f"badge-info=;badges={badge};color=;display-name={user.login};emotes=;"
            f"first-msg={int(first_message)};flags=;id={message_id};mod={int(user.badge == 'moderator')};"
            f"room-id={channel.id};subscriber=0;tmi-sent-ts=1767225600000;turbo=0;"
            f"user-id={user.id};user-type=;vip={int(user.badge == 'vip')}"
        )
        outgoing = f"@{tags} :{user.login}!{user.login}@127.0.0.1 PRIVMSG #{channel.login} :{text}\r\n"
        asyncio.run_coroutine_threadsafe(self._send(outgoing), self._loop).result(IO_TIMEOUT)
        return message_id

    def whisper(self, text: str, *, user: Chatter) -> None:
        """以 user 的身分私訊 bot（IRC WHISPER）。"""
        tags = f"badges=;color=;display-name={user.login};emotes=;message-id=1;thread-id=1;turbo=0;user-id={user.id};user-type="
        outgoing = f"@{tags} :{user.login}!{user.login}@127.0.0.1 WHISPER {BOT_LOGIN} :{text}\r\n"
        asyncio.run_coroutine_threadsafe(self._send(outgoing), self._loop).result(IO_TIMEOUT)

    def reply(self, message_id: str, *, timeout: float = IO_TIMEOUT) -> str | None:
        with self._condition:
            self._condition.wait_for(lambda: message_id in self._replies or self._exited, timeout)
            if self._exited:
                raise Failure("Twitch bot 提早結束")
            return self._replies.get(message_id)

    def chat_messages(self, channel: Chatter) -> list[str]:
        with self._condition:
            return self._chat_messages[channel.login].copy()

    @contextmanager
    def reject_chat_delete(self, channel: Chatter) -> Iterator[None]:
        with self._condition:
            self._reject_deletes.add(str(channel.id))
        try:
            yield
        finally:
            with self._condition:
                self._reject_deletes.remove(str(channel.id))

    async def _send(self, line: str) -> None:
        if self._ws is None or self._ws.closed:
            raise Failure("Twitch bot 未連上假 IRC")
        await self._ws.send_str(line)

    async def _irc(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws = ws
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            for line in message.data.splitlines():
                if line.startswith("NICK "):
                    await ws.send_str(f":tmi.twitch.tv 001 {BOT_LOGIN} :Welcome\r\n")
                elif line.startswith("JOIN "):
                    for room in line.split()[1].split(","):
                        channel = self._channels[room.removeprefix("#")]
                        await ws.send_str(
                            f":{BOT_LOGIN}!{BOT_LOGIN}@127.0.0.1 JOIN {room}\r\n"
                            f"@room-id={channel.id};followers-only=-1 :tmi.twitch.tv ROOMSTATE {room}\r\n"
                        )
                        with self._condition:
                            self._joined.add(channel.login)
                            self._condition.notify_all()
                elif line.startswith("PING "):
                    await ws.send_str(f"PONG {line.removeprefix('PING ')}\r\n")
                elif line.startswith("PRIVMSG #"):
                    room, _, content = line.removeprefix("PRIVMSG #").partition(" :")
                    with self._condition:
                        self._chat_messages[room].append(content)
                elif line.startswith("@reply-parent-msg-id="):
                    tags, _, message = line.partition(" PRIVMSG #")
                    content = message.partition(" :")[2]
                    if content:
                        with self._condition:
                            self._replies[tags.removeprefix("@reply-parent-msg-id=")] = content
                            self._condition.notify_all()
        return ws

    async def _validate(self, request: web.Request) -> web.Response:
        data = {"client_id": CLIENT_ID, "scopes": [scope.value for scope in AuthScope], "expires_in": 7200}
        if request.headers.get("Authorization", "").split()[-1:] == [BOT_TOKEN]:
            data.update(login=BOT_LOGIN, user_id=str(BOT_ID))
        return web.json_response(data)

    async def _token(self, _: web.Request) -> web.Response:
        return web.json_response({"access_token": "e2e-twitch-app-token", "expires_in": 7200, "token_type": "bearer"})

    async def _helix(self, request: web.Request) -> web.Response:
        path = request.path.removeprefix("/helix/")
        call = HelixCall(
            request.method, path, dict(request.query), await request.json() if request.can_read_body else None
        )
        with self._condition:
            self._calls.append(call)
            self._condition.notify_all()
        if path == "users" and call.method == "GET":
            ids, names = request.query.getall("id", []), request.query.getall("login", [])
            users = [_user(BOT_ID, BOT_LOGIN), *(_user(c.id, c.login) for c in self._channels.values())]
            data = (
                [user for user in users if user["id"] in ids or user["login"] in names] if ids or names else users[:1]
            )
            return web.json_response({"data": data, "pagination": {}})
        if path == "streams" and call.method == "GET":
            ids = self._live_ids.intersection(request.query.getall("user_id", []))
            data = [self._stream(channel) for channel in self._channels.values() if str(channel.id) in ids]
            return web.json_response({"data": data, "pagination": {}})
        if path in {"eventsub/subscriptions", "moderation/blocked_terms"} and call.method == "GET":
            return web.json_response({"data": [], "pagination": {}, "total": 0})
        if path == "moderation/moderators" and call.method == "GET":
            return web.json_response(
                {"data": [{"user_id": str(BOT_ID), "user_login": BOT_LOGIN, "user_name": BOT_LOGIN}]}
            )
        if path == "moderation/enforcements/status" and call.method == "POST":
            data = [{"msg_id": item["msg_id"], "is_permitted": True} for item in (call.body or {}).get("data", [])]
            return web.json_response({"data": data})
        if path == "moderation/chat" and call.method == "DELETE":
            with self._condition:
                rejected = call.query.get("broadcaster_id") in self._reject_deletes
            if rejected or not call.query.get("message_id"):
                return web.json_response({"error": "Bad Request", "message": "Message cannot be deleted"}, status=400)
            return web.Response(status=204)
        if path == "search/categories" and call.method == "GET":
            data = [
                {"id": key, "name": name, "box_art_url": ""} for key, name in _CATEGORIES.items() if key != "921000001"
            ]
            return web.json_response({"data": data, "pagination": {}})
        if path == "channels":
            return self._channel_info(request, call)
        if path == "eventsub/subscriptions" and call.method == "POST":
            return self.eventsub.subscribe(call.body or {})
        return web.json_response(
            {"error": "Not Found", "message": f"Unhandled Helix: {call.method} {path}"}, status=404
        )

    def _channel_info(self, request: web.Request, call: HelixCall) -> web.Response:
        channel_id = call.query["broadcaster_id"]
        title, game_id = self._stream_info[channel_id]
        if call.method == "PATCH":
            token = broadcaster_token(int(channel_id))
            if (
                request.headers.get("Client-Id") != self._broadcaster_client_id
                or request.headers.get("Authorization") != f"Bearer {token}"
            ):
                return web.json_response({"error": "Forbidden", "message": "Broadcaster token required"}, status=403)
            values = call.body or {}
            self._stream_info[channel_id] = (values.get("title", title), values.get("game_id", game_id))
            return web.Response(status=204)
        channel = next(channel for channel in self._channels.values() if str(channel.id) == channel_id)
        return web.json_response(
            {
                "data": [
                    {
                        "broadcaster_id": channel_id,
                        "broadcaster_login": channel.login,
                        "broadcaster_name": channel.login,
                        "broadcaster_language": "zh",
                        "game_id": game_id,
                        "game_name": _CATEGORIES[game_id],
                        "title": title,
                        "delay": 0,
                        "tags": [],
                        "content_classification_labels": [],
                        "is_branded_content": False,
                    }
                ]
            }
        )

    @staticmethod
    def _stream(channel: Chatter) -> dict:
        return {
            "id": f"{channel.id}01",
            "user_id": str(channel.id),
            "user_login": channel.login,
            "user_name": channel.login,
            "game_id": "921000001",
            "game_name": INITIAL_GAME,
            "type": "live",
            "title": LIVE_TITLE,
            "viewer_count": 3,
            "started_at": LIVE_STARTED_AT.isoformat(),
            "language": "zh",
            "thumbnail_url": "http://127.0.0.1/thumb-{width}x{height}.jpg",
            "tag_ids": [],
            "tags": ["E2E"],
            "is_mature": False,
        }

    async def _serve(self) -> tuple[web.AppRunner, int]:
        app = web.Application()
        app.router.add_get("/irc", self._irc)
        app.router.add_get("/oauth2/validate", self._validate)
        app.router.add_post("/oauth2/token", self._token)
        app.router.add_route("*", "/helix/{endpoint:.*}", self._helix)
        runner = web.AppRunner(app, shutdown_timeout=IO_TIMEOUT)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
        except BaseException:
            await runner.cleanup()
            raise
        return runner, runner.addresses[0][1]

    def _read_stdout(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                with self._condition:
                    self._logs.append(line)
                    if ">> twitchBot: online <<" in line:
                        self._online = True
                        self._condition.notify_all()
        with self._condition:
            self._exited = True
            self._condition.notify_all()

    @contextmanager
    def run(self, env: dict[str, str]) -> Iterator[FakeTwitch]:
        thread = Thread(target=self._loop.run_forever, name="e2e-fake-twitch", daemon=True)
        thread.start()
        try:
            runner, port = asyncio.run_coroutine_threadsafe(self._serve(), self._loop).result(IO_TIMEOUT)
            try:
                process = subprocess.Popen(
                    [sys.executable, "-B", "-u", "-m", "e2e.twitch_launcher", str(port)],
                    cwd=ROOT,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                )
                log_reader = Thread(target=self._read_stdout, args=(process,), daemon=True)
                log_reader.start()
                try:
                    with self._condition:
                        ready = self._condition.wait_for(
                            lambda: self._exited or (self._online and self._joined == self._channels.keys()),
                            START_TIMEOUT,
                        )
                        if self._exited or not ready:
                            missing = sorted(self._channels.keys() - self._joined)
                            raise Failure(f"Twitch bot 未完成啟動，未加入的聊天室：{missing}")
                    yield self
                except Failure as error:
                    with self._condition:
                        raise Failure(f"{error}\nTwitch bot 最後輸出：\n{''.join(self._logs)}") from error
                finally:
                    process.terminate()
                    process.wait(timeout=IO_TIMEOUT)
                    log_reader.join(timeout=IO_TIMEOUT)
            finally:
                asyncio.run_coroutine_threadsafe(self.eventsub.close(), self._loop).result(IO_TIMEOUT)
                asyncio.run_coroutine_threadsafe(runner.cleanup(), self._loop).result(IO_TIMEOUT + 1)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            thread.join(timeout=IO_TIMEOUT)
            self._loop.close()
