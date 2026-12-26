"""假 Discord：真的 `DiscordBot` 連本機的假 gateway 與假 REST，情境從外面送指令、看 Discord 收到什麼。

情境只用 `FakeDiscord` 的三件事：
- 建伺服器與成員：`GuildSpec`（e2e/fakes.py）決定 bot 啟動時看到的世界。
- 送進去：`command()`、`message()`、`press()`。
- 看出來：`command()` 的回覆、`requests`（bot 對 Discord 發出的每個 REST 呼叫）、`sent_messages()`。

payload 與 gateway 的細節都留在這個檔案；py-cord 升版造成欄位不符時，這裡會先紅。
只連 127.0.0.1：`Route.API_BASE_URL` 改到本機，並在 HTTP 層擋掉任何其他位址，不使用正式 token。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from aiohttp import WSMsgType, web
from discord import Permissions, SlashCommand, UserCommand
from discord.http import HTTPClient, Route
from discord.utils import MISSING, time_snowflake, utcnow

from e2e.fakes import BOT_ID, GuildSpec, MemberSpec

TOKEN = "e2e-fake-token"
READY_TIMEOUT = 60
REPLY_TIMEOUT = 15
_NO_COLORS = {"primary_color": 0, "secondary_color": None, "tertiary_color": None}
_TIME = "2026-01-01T00:00:00+00:00"
_DM_CHANNEL_ID = 9100000000002001
_COMMAND_ROUTE = re.compile(r"/applications/(?P<app>\d+)(?:/guilds/(?P<guild>\d+))?/commands")


@dataclass(frozen=True)
class RestCall:
    method: str
    path: str  # 不含 /api/v10
    body: Any
    query: dict[str, str]


@dataclass
class Reply:
    """bot 對一個互動的回覆：第一則（含 defer 之後補上的）訊息內容。"""

    content: str | None = None
    embeds: list[dict] = field(default_factory=list)
    ephemeral: bool = False
    #: 互動 callback 的 type：4 直接回覆、5 先 defer、7/6 更新訊息
    callback_type: int = 0
    raw: Any = None
    message_id: int | None = None

    @property
    def text(self) -> str:
        """內容與 embed 的文字合在一起，方便情境用「含有某段字」判斷。"""
        parts = [self.content or ""]
        for embed in self.embeds:
            parts += [str(embed.get("title", "")), str((embed.get("author") or {}).get("name", ""))]
            parts.append(str(embed.get("description", "")))
            parts += [f"{f.get('name', '')} {f.get('value', '')}" for f in embed.get("fields", [])]
        return "\n".join(p for p in parts if p)


def _user(uid: int, name: str, bot: bool = False) -> dict:
    return {"id": str(uid), "username": name, "discriminator": "0", "avatar": None, "bot": bot, "global_name": name}


@dataclass(frozen=True)
class UserOption:
    id: int


class FakeDiscord:
    def __init__(self, guilds: list[GuildSpec]):
        self.guilds = guilds
        self.requests: list[RestCall] = []
        self.bot = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._runner: web.AppRunner | None = None
        self._port = 0
        self._ws: web.WebSocketResponse | None = None
        self._seq = 0
        self._zlib = zlib.compressobj()
        self._next_id = 9180000000000000
        self._next_command_id = 9199000000000000
        self._registered_commands: dict[int | None, list[dict]] = {}
        # 互動 id -> 等回覆的 future 與已收到的回覆
        self._waiting: dict[str, asyncio.Future] = {}
        self._replies: dict[str, Reply] = {}
        self._messages: dict[str, dict] = {}
        self._rest_errors: dict[tuple[str, str], int] = {}
        self._channels: dict[str, dict] = {}
        self._created_roles: dict[int, list[dict]] = {}
        self._member_roles = {
            (guild.id, member.id): {str(role) for role in member.roles}
            for guild in guilds
            for member in guild.members
            if member.roles
        }
        self._member_nicks: dict[tuple[int, int], str | None] = {}
        self._member_updates: dict[tuple[int, int], list[asyncio.Task]] = {}
        self._presence: asyncio.Event | None = None
        self._runtime = None
        self._on_created = None
        self._message_done: dict[int, asyncio.Future] = {}
        self._register_jobs = False
        self._lock: asyncio.Lock | None = None
        self._channel_of_token: dict[str, str] = {}
        self._last_by_token: dict[str, dict] = {}
        self._token_to_interaction: dict[str, str] = {}
        self._running_events = 0
        #: 事件監聽器拋出的例外：(事件名稱, 例外的 repr)；情境用來確認「沒有 IndexError」
        self.listener_errors: list[tuple[str, str]] = []

    # ---- 啟動與結束 ----
    def start(self, rt, on_created=None) -> Any:
        """啟動假伺服器與真的 DiscordBot（在自己的執行緒與 event loop），READY 後回傳 bot。"""
        self._runtime = rt
        self._on_created = on_created
        self._ready = threading.Event()
        self._error = None
        self._thread = threading.Thread(
            target=self._thread_main, args=(rt, on_created), name="e2e-fake-discord", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(READY_TIMEOUT):
            raise RuntimeError("假 Discord 啟動逾時：bot 沒有在時限內收到 READY 與 GUILD_CREATE")
        if self._error is not None:
            raise RuntimeError(f"假 Discord 啟動失敗：{self._error!r}") from self._error
        return self.bot

    def restart(self, *, register_jobs: bool = False) -> Any:
        """保留 Discord 資料，讓新的 DiscordBot 重新 IDENTIFY 並由 on_ready 還原介面。"""
        from starlib.messaging import bus

        self.stop()
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("舊 DiscordBot 未在時限內關閉")
        # 假 Discord 在同一 process 模擬重啟，新的 bot 需要和真正重啟一樣取得新的 bus。
        with bus._default_lock:
            bus._default_bus = None
        self._register_jobs = register_jobs
        return self.start(self._runtime, self._on_created)

    def stop(self) -> None:
        if self._loop is None or self.bot is None:
            return
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        try:
            future.result(10)
        except Exception:  # noqa: BLE001 結束時的錯誤不蓋過情境結果
            pass
        if self._thread is not None:
            self._thread.join(timeout=10)

    async def _shutdown(self) -> None:
        await self.bot.close()

    def _thread_main(self, rt, on_created) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main(rt, on_created))
        except BaseException as e:  # noqa: BLE001 帶回啟動的執行緒
            self._error = e
            self._ready.set()
        finally:
            self._loop.close()

    async def _main(self, rt, on_created) -> None:
        self._lock = asyncio.Lock()
        self._presence = asyncio.Event()
        app = web.Application()
        app.router.add_get("/gw", self._gateway)
        app.router.add_route("*", "/api/v10/{tail:.*}", self._rest)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self._port = site._server.sockets[0].getsockname()[1]  # pyright: ignore[reportOptionalMemberAccess]
        base = f"http://127.0.0.1:{self._port}"
        Route.API_BASE_URL = base + "/api/v{API_VERSION}"
        _only_local(base)

        from starDiscord import DiscordBot

        bot = DiscordBot("4", rt)
        bot.auto_sync_commands = False  # 不對 Discord 同步指令
        bot.scheduler.start = partial(bot.scheduler.start, paused=True)
        if on_created is not None:
            on_created(bot)  # cog 載入與 on_ready 會讀 sclient.bot，要在這之前就掛上
        run_event = bot._run_event

        async def track_message(coro, event_name, *args, **kwargs):
            self._running_events += 1
            try:
                await run_event(coro, event_name, *args, **kwargs)
            finally:
                self._running_events -= 1
            if event_name == "on_message" and coro.__name__ == "on_message" and coro.__module__.endswith(".bot_event"):
                future = self._message_done.get(args[0].id)
                if future is not None and not future.done():
                    future.set_result(None)

        bot._run_event = track_message
        schedule_event = bot._schedule_event

        def track_member_update(coro, event_name, *args, **kwargs):
            task = schedule_event(coro, event_name, *args, **kwargs)
            if event_name == "on_member_update":
                after = args[1]
                if (listeners := self._member_updates.get((after.guild.id, after.id))) is not None:
                    listeners.append(task)
            return task

        bot._schedule_event = track_member_update
        real_on_error = bot.on_error

        async def record_error(event_method, *args, **kwargs):
            self.listener_errors.append((event_method, repr(sys.exc_info()[1])))
            await real_on_error(event_method, *args, **kwargs)

        bot.on_error = record_error
        bot.load_all_extensions()
        if self._register_jobs:
            sys.modules[type(bot.cogs["task"]).__module__].debug_mode = False
        self.bot = bot
        task = asyncio.create_task(bot.start(TOKEN))
        waiter = asyncio.create_task(bot.wait_until_ready())
        done, _ = await asyncio.wait({task, waiter}, timeout=READY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()  # bot 提早結束：把原因帶出去
        if waiter not in done:
            raise TimeoutError(f"bot 在 {READY_TIMEOUT} 秒內沒有收到 READY 與全部的 GUILD_CREATE")
        await asyncio.wait_for(self._presence.wait(), READY_TIMEOUT)
        self._ready.set()
        try:
            await task
        finally:
            if self._ws is not None and not self._ws.closed:
                await self._ws.close()
            await self._runner.cleanup()

    # ---- 假 gateway ----
    async def _send(self, op: dict) -> None:
        assert self._ws is not None
        await self._ws.send_bytes(self._zlib.compress(json.dumps(op).encode()) + self._zlib.flush(zlib.Z_SYNC_FLUSH))

    async def _dispatch(self, name: str, data: dict) -> None:
        async with self._lock:  # pyright: ignore[reportOptionalContextManager]
            self._seq += 1
            await self._send({"op": 0, "t": name, "s": self._seq, "d": data})

    async def _gateway(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws, self._zlib, self._seq = ws, zlib.compressobj(), 0
        await self._send({"op": 10, "d": {"heartbeat_interval": 30000}})
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            payload = json.loads(msg.data)
            if payload["op"] == 2:  # IDENTIFY
                await self._dispatch(
                    "READY",
                    {
                        "v": 10,
                        "user": _user(BOT_ID, "星羽", True),
                        "guilds": [{"id": str(g.id), "unavailable": True} for g in self.guilds],
                        "session_id": "e2e",
                        "resume_gateway_url": f"ws://127.0.0.1:{self._port}/gw",
                        "application": {"id": str(BOT_ID), "flags": 0},
                    },
                )
                for guild in self.guilds:
                    await self._dispatch("GUILD_CREATE", self._guild_payload(guild))
            elif payload["op"] == 1:  # heartbeat
                await self._send({"op": 11})
            elif payload["op"] == 3 and self._presence is not None:
                self._presence.set()
        return ws

    def _role_for(self, guild: GuildSpec, bits: int) -> int:
        distinct = sorted({m.permissions for m in guild.members if m.permissions})
        return guild.id + 10000 + distinct.index(bits)

    def _guild_payload(self, g: GuildSpec) -> dict:
        def role(rid: int, name: str, bits: int, pos: int) -> dict:
            return {
                "id": str(rid),
                "name": name,
                "permissions": str(bits),
                "position": pos,
                "color": 0,
                "colors": _NO_COLORS,
                "hoist": False,
                "managed": False,
                "mentionable": True,
            }

        distinct = sorted({m.permissions for m in g.members if m.permissions})
        roles = [role(g.id, "@everyone", 0, 0)]
        roles += [role(rid, name, 0, 50 + i) for i, (rid, name) in enumerate(g.roles)]
        bot_bits = {m.permissions for m in g.members if m.bot}
        roles += [
            role(self._role_for(g, bits), f"權限 {bits}", bits, 100 + i if bits in bot_bits else i + 1)
            for i, bits in enumerate(distinct)
        ]
        roles.extend(self._created_roles.get(g.id, []))
        return {
            "id": str(g.id),
            "name": g.name,
            "icon": None,
            "owner_id": str(g.owner_id),
            "unavailable": False,
            "large": False,
            "member_count": len(g.members),
            "features": [],
            "premium_tier": 0,
            "verification_level": 0,
            "afk_timeout": 300,
            "default_message_notifications": 0,
            "explicit_content_filter": 0,
            "mfa_level": 0,
            "system_channel_flags": 0,
            "preferred_locale": "zh-TW",
            "roles": roles,
            "emojis": [],
            "stickers": [],
            "members": [self._member_payload(g, m) for m in g.members],
            "channels": [
                {
                    "id": str(c.id),
                    "type": c.type,
                    "name": c.name,
                    "position": c.position,
                    "permission_overwrites": [],
                    "guild_id": str(g.id),
                    **({"bitrate": 64000, "user_limit": 0} if c.type == 2 else {}),
                }
                for c in g.channels
            ]
            + [c for c in self._channels.values() if c["guild_id"] == str(g.id)],
            "threads": [],
            "presences": [],
            "voice_states": [
                {
                    "user_id": str(member.id),
                    "channel_id": str(member.voice_channel_id),
                    "session_id": f"voice-{member.id}",
                }
                for member in g.members
                if member.voice_channel_id is not None
            ],
            "stage_instances": [],
            "guild_scheduled_events": [],
        }

    def _member_payload(self, g: GuildSpec, m: MemberSpec) -> dict:
        roles = [str(self._role_for(g, m.permissions))] if m.permissions else []
        return {
            "user": _user(m.id, m.name, m.bot),
            "roles": roles + sorted(self._member_roles.get((g.id, m.id), set())),
            "nick": self._member_nicks.get((g.id, m.id)),
            "joined_at": _TIME,
            "deaf": False,
            "mute": False,
            "flags": 0,
        }

    # ---- 假 REST ----
    def _snowflake(self) -> str:
        # py-cord 由 ID 推得 `created_at`，產品拿它比先後；所以 ID 帶現在時間，同一毫秒內遞增
        self._next_id = max(self._next_id + 1, time_snowflake(utcnow()))
        return str(self._next_id)

    def _message(self, channel_id: str, body: dict | None, guild_id: str | None = None) -> dict:
        body = body or {}
        message = {
            "id": self._snowflake(),
            "channel_id": channel_id,
            "content": body.get("content", ""),
            "author": _user(BOT_ID, "星羽", True),
            "timestamp": _TIME,
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": body.get("embeds", []),
            "components": body.get("components", []),
            "pinned": False,
            "type": 0,
            "flags": body.get("flags", 0),
        }
        if "message_reference" in body:
            message["message_reference"] = body["message_reference"]
        if guild_id:
            message["guild_id"] = guild_id
        self._messages[message["id"]] = message
        return message

    async def _rest(self, request: web.Request) -> web.Response:
        body = None
        if request.can_read_body:
            if request.content_type in (
                "multipart/form-data",
                "application/x-www-form-urlencoded",
            ):  # 互動回覆的 JSON 放在 payload_json 欄位
                form = await request.post()
                body = json.loads(str(form.get("payload_json", "{}")))
            else:
                try:
                    body = await request.json()
                except ValueError:
                    body = None
        path = request.path.removeprefix("/api/v10")
        call = RestCall(request.method, path, body, dict(request.query))
        self.requests.append(call)
        parts = path.strip("/").split("/")
        method = request.method

        def ok(obj: Any, status: int = 200) -> web.Response:
            return web.Response(body=json.dumps(obj).encode(), status=status, content_type="application/json")

        if status := self._rest_errors.get((method, path)):
            return ok({"message": f"E2E Discord HTTP {status}", "code": 0}, status)
        if path == "/users/@me":
            return ok(_user(BOT_ID, "星羽", True))
        if path in ("/gateway", "/gateway/bot"):
            return ok({"url": f"ws://127.0.0.1:{self._port}/gw", "shards": 1})
        if path == "/soundboard-default-sounds":
            return ok([])
        command_route = _COMMAND_ROUTE.fullmatch(path)
        if command_route is not None and method in {"GET", "PUT"}:
            application_id, guild = command_route.groups()
            guild_id = int(guild) if guild is not None else None
            if method == "PUT":
                self._store_commands(application_id, guild_id, body)
            return ok(self._registered_commands.get(guild_id, []))
        if len(parts) == 3 and parts[0] == "guilds" and parts[2] == "roles" and method == "POST":
            guild_id = int(parts[1])
            role = {
                "name": "new role",
                "permissions": "0",
                "color": 0,
                "colors": _NO_COLORS,
                "hoist": False,
                "mentionable": False,
                **(body or {}),
                "id": self._snowflake(),
                "position": 1,
                "managed": False,
            }
            self._created_roles.setdefault(guild_id, []).append(role)
            await self._dispatch("GUILD_ROLE_CREATE", {"guild_id": parts[1], "role": role})
            return ok(role, 201)
        if len(parts) == 6 and parts[0] == "guilds" and parts[2] == "members" and parts[4] == "roles":
            roles = self._member_roles.setdefault((int(parts[1]), int(parts[3])), set())
            if method == "PUT":
                roles.add(parts[5])
                return web.Response(status=204)
            if method == "DELETE":
                roles.discard(parts[5])
                return web.Response(status=204)
        if len(parts) == 4 and parts[0] == "guilds" and parts[2] == "members" and method == "PATCH":
            guild = self._guild(int(parts[1]))
            member = next(m for m in guild.members if m.id == int(parts[3]))
            return ok({**self._member_payload(guild, member), **(body or {})})
        if len(parts) == 4 and parts[0] == "guilds" and parts[2] == "bans":
            if method == "GET":
                return ok({"message": "Unknown Ban", "code": 10026}, 404)
            if method == "PUT":
                return web.Response(status=204)
        if len(parts) == 3 and parts[0] == "guilds" and parts[2] == "channels" and method == "POST":
            channel = {
                "id": self._snowflake(),
                "guild_id": parts[1],
                "position": 0,
                "permission_overwrites": [],
                **(body or {}),
            }
            self._channels[channel["id"]] = channel
            await self._dispatch("CHANNEL_CREATE", channel)
            return ok(channel, 201)
        if len(parts) == 2 and parts[0] == "channels" and (channel := self._channels.get(parts[1])) is not None:
            if method == "GET":
                return ok(channel)
            if method == "PATCH":
                channel.update(body or {})
                await self._dispatch("CHANNEL_UPDATE", channel)
                return ok(channel)
            if method == "DELETE":
                del self._channels[parts[1]]
                await self._dispatch("CHANNEL_DELETE", channel)
                return ok(channel)
        if parts[0] == "channels" and parts[2:3] == ["messages"] and len(parts) == 3 and method == "GET":
            return ok([])
        if parts[0] == "channels" and parts[2:3] == ["typing"] and method == "POST":
            return web.Response(status=204)
        if parts[0] == "channels" and parts[2:4] == ["messages", "pins"] and method == "PUT":
            if pinned := self._messages.get(parts[4]):
                pinned["pinned"] = True
            return web.Response(status=204)
        if parts[0] == "channels" and parts[2:3] == ["messages"] and method == "POST":
            channel_id = parts[1]
            return ok(self._message(channel_id, body, self._guild_of_channel(channel_id)))
        if parts[0] == "channels" and parts[2:3] == ["messages"] and len(parts) == 4:
            message = self._messages.get(parts[3])
            if message is None or message["channel_id"] != parts[1]:
                return ok({"message": "Unknown Message", "code": 10008}, 404)
            if method == "GET":
                return ok(message)
            if method == "PATCH":
                message.update({k: v for k, v in (body or {}).items() if k in ("content", "embeds", "components")})
                return ok(message)
            if method == "DELETE":
                del self._messages[parts[3]]
                return web.Response(status=204)
        if parts[0] == "channels" and method == "DELETE":
            return web.Response(status=204)
        if parts[0] == "channels" and "reactions" in parts and method == "PUT":
            return web.Response(status=204)
        if parts[0] == "interactions" and parts[-1] == "callback":
            message = self._on_callback(parts[1], body or {})
            resource = {"type": (body or {}).get("type", 4)}
            if message is not None:
                resource["message"] = message
            return ok({"interaction": {"id": parts[1]}, "resource": resource})
        if parts[0] == "webhooks" and len(parts) >= 3:
            token = parts[2]
            if method == "POST":  # followup
                message = self._message(self._channel_of_token.get(token, "0"), (body or {}))
                self._on_followup(token, message)
                return ok(message)
            if method == "PATCH" and parts[3:4] == ["messages"]:  # 編輯 @original
                message = self._message(self._channel_of_token.get(token, "0"), (body or {}))
                self._on_followup(token, message)
                return ok(message)
            if method == "GET" and parts[3:4] == ["messages"]:
                return ok(self._last_by_token.get(token) or self._message("0", {}))
            if method == "DELETE":
                return web.Response(status=204)
        return ok({"message": f"假 Discord 尚未支援 {method} {path}", "code": 0}, 404)

    def _store_commands(self, application_id: str, guild_id: int | None, commands: list[dict]) -> None:
        existing = {
            (command["name"], command["type"]): command["id"] for command in self._registered_commands.get(guild_id, [])
        }
        scope = {"guild_id": str(guild_id)} if guild_id is not None else {}
        registered = []
        for command in commands:
            kind = command.get("type", SlashCommand.type)
            command_id = existing.get((command["name"], kind))
            if command_id is None:
                self._next_command_id += 1
                command_id = str(self._next_command_id)
            registered.append(
                {
                    **command,
                    **scope,
                    "id": command_id,
                    "application_id": application_id,
                    "type": kind,
                    "version": command_id,
                }
            )
        self._registered_commands[guild_id] = registered

    def _guild_of_channel(self, channel_id: str) -> str | None:
        if channel := self._channels.get(channel_id):
            return channel["guild_id"]
        for g in self.guilds:
            if any(str(c.id) == channel_id for c in g.channels):
                return str(g.id)
        return None

    # ---- 互動回覆的收集 ----
    def _on_callback(self, interaction_id: str, body: dict) -> dict | None:
        reply = self._replies.setdefault(interaction_id, Reply())
        reply.callback_type = body.get("type", 0)
        data = body.get("data") or {}
        reply.content = data.get("content", reply.content)
        reply.embeds = data.get("embeds", reply.embeds)
        reply.ephemeral = bool(data.get("flags", 0) & 64)
        reply.raw = body
        message = None
        if reply.callback_type == 4:
            token = next(token for token, iid in self._token_to_interaction.items() if iid == interaction_id)
            channel = self._channel_of_token[token]
            message = self._message(channel, data, self._guild_of_channel(channel))
            self._last_by_token[token] = message
            reply.message_id = int(message["id"])
        if reply.callback_type not in (5, 6):
            self._finish(interaction_id)
        return message

    def _on_followup(self, token: str, message: dict) -> None:
        interaction_id = self._token_to_interaction.get(token)
        self._last_by_token[token] = message
        if interaction_id is None:
            return
        reply = self._replies.setdefault(interaction_id, Reply())
        reply.content = message.get("content") or reply.content
        reply.embeds = message.get("embeds") or reply.embeds
        reply.ephemeral = reply.ephemeral or bool(message.get("flags", 0) & 64)
        reply.message_id = int(message["id"])
        self._finish(interaction_id)

    def _finish(self, interaction_id: str) -> None:
        future = self._waiting.get(interaction_id)
        if future is not None and not future.done():
            future.set_result(self._replies[interaction_id])

    # ---- 給情境用的介面 ----
    def _run(self, coro, timeout: float = REPLY_TIMEOUT + 5):
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def run(self, coro) -> Any:
        """在 bot 的 event loop 上跑 coroutine 並等結果；用來等 bot 開出的背景工作。"""
        return self._run(coro)

    def autocomplete(
        self, guild_id: int, user_id: int, name: str, option: str, typed: str = ""
    ) -> list[tuple[str, str]]:
        """使用者在指令 `name` 的 `option` 欄打字時看到的選項，(顯示名稱, 值)。"""
        return self._run(self._autocomplete(guild_id, user_id, name, option, typed))

    def sent_messages(self, channel_id: int | None = None) -> list[RestCall]:
        """bot 發出的訊息（POST /channels/{id}/messages），可只看某個頻道。"""
        return [
            c
            for c in list(self.requests)
            if c.method == "POST"
            and c.path.startswith("/channels/")
            and c.path.endswith("/messages")
            and (channel_id is None or c.path.split("/")[2] == str(channel_id))
        ]

    @contextmanager
    def reject(self, method: str, path: str, status: int) -> Iterator[None]:
        """指定的 Discord REST 請求在此區塊內固定回傳錯誤，包含 client 的重試。"""
        key = (method, path)
        self._rest_errors[key] = status
        try:
            yield
        finally:
            del self._rest_errors[key]

    def message_snapshot(self, message_id: int) -> dict:
        async def snapshot() -> dict:
            return json.loads(json.dumps(self._messages[str(message_id)]))

        return self._run(snapshot())

    @contextmanager
    def message_scope(self) -> Iterator[None]:
        async def ids() -> set[str]:
            return set(self._messages)

        async def clear_new(before: set[str]) -> None:
            for message_id in self._messages.keys() - before:
                del self._messages[message_id]

        before = self._run(ids())
        try:
            yield
        finally:
            self._run(clear_new(before))

    def seed_message(self, channel_id: int, content: str) -> int:
        async def create() -> int:
            channel = str(channel_id)
            return int(self._message(channel, {"content": content}, self._guild_of_channel(channel))["id"])

        return self._run(create())

    def clear_member_role(self, guild_id: int, member_id: int, role_id: int) -> None:
        async def clear() -> None:
            self._member_roles.get((guild_id, member_id), set()).discard(str(role_id))

        self._run(clear())

    def clear_channel(self, channel_id: int) -> None:
        async def clear() -> None:
            if channel := self._channels.pop(str(channel_id), None):
                await self._dispatch("CHANNEL_DELETE", channel)

        self._run(clear())

    def sync_commands(self) -> None:
        """手動同步全域與測試伺服器的指令，含重啟後已移除的伺服器指令。"""
        self._run(self.bot.sync_commands(check_guilds=[guild.id for guild in self.guilds]))

    def registered_commands(self, guild_id: int | None) -> frozenset[str]:
        """取全域或指定伺服器最近同步的指令名稱。"""
        return frozenset(command["name"] for command in self._registered_commands.get(guild_id, []))

    def invoke_command(
        self,
        guild_id: int | None,
        user_id: int,
        name: str,
        options: dict[str, Any] | None = None,
        channel_id: int | None = None,
    ) -> Reply:
        """以 user_id 的身分執行斜線指令，guild_id=None 表示私訊。
        等到 bot 回覆（含先 defer 再補上的回覆）才回傳；逾時視為失敗。"""
        return self._run(self._command(guild_id, user_id, name, options or {}, channel_id))

    command = invoke_command

    def invoke_user_command(
        self, name: str, *, guild_id: int, channel_id: int, invoker_id: int, target_id: int
    ) -> Reply:
        """在伺服器內執行使用者右鍵指令並等待回覆。"""
        return self._run(self._user_command(name, guild_id, channel_id, invoker_id, target_id))

    def message(self, guild_id: int, channel_id: int, user_id: int, content: str) -> int:
        """送出 MESSAGE_CREATE，等訊息監聽器完成，即使沒有對外回覆也能確認事件已處理。"""
        return self._run(self._message_create(guild_id, channel_id, user_id, content))

    def press(self, guild_id: int, channel_id: int, user_id: int, message_id: int, custom_id: str) -> Reply:
        """以 user_id 的身分按下訊息上的按鈕，回傳 bot 對這次互動的回覆。"""
        return self._run(self._press(guild_id, channel_id, user_id, message_id, custom_id))

    def member_join(self, guild_id: int, user_id: int, name: str = "New Member") -> None:
        """派送 GUILD_MEMBER_ADD：user_id 加入伺服器（不在固定資料裡的人也可以）；等所有事件監聽器跑完才回傳。"""
        self._run(self._member_join(guild_id, user_id, name))

    def update_member(
        self, guild_id: int, user_id: int, *, nick: str | None = MISSING, roles: list[int] | None = None
    ) -> None:
        """更新固定成員，等待 GUILD_MEMBER_UPDATE 的監聽器完成。nick=None 會清除暱稱。"""
        self._run(self._update_member(guild_id, user_id, nick, roles))

    def audit_log_entry(self, guild_id: int, action: int, user_id: int, target_id: int | None = None) -> None:
        """派送 GUILD_AUDIT_LOG_ENTRY_CREATE：user_id 在伺服器做了 action（discord.AuditLogAction 的值）。
        user_id 必須是伺服器的成員（py-cord 只在使用者已快取時才觸發 on_audit_log_entry）。等監聽器跑完才回傳。"""
        self._run(self._audit_log_entry(guild_id, action, user_id, target_id))

    async def _settle(self) -> None:
        """派送事件後等到沒有監聽器在跑：先讓 gateway 把事件交給 bot，再等執行中的監聽器結束。"""
        await asyncio.sleep(0.3)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPLY_TIMEOUT
        while self._running_events and loop.time() < deadline:
            await asyncio.sleep(0.05)

    async def _member_join(self, guild_id: int, user_id: int, name: str) -> None:
        guild = self._guild(guild_id)
        spec = next((m for m in guild.members if m.id == user_id), None) or MemberSpec(user_id, name)
        await self._dispatch("GUILD_MEMBER_ADD", {**self._member_payload(guild, spec), "guild_id": str(guild_id)})
        await self._settle()

    async def _update_member(self, guild_id: int, user_id: int, nick: str | None, roles: list[int] | None) -> None:
        guild = self._guild(guild_id)
        member = next(m for m in guild.members if m.id == user_id)
        key = (guild_id, user_id)
        if key in self._member_updates:
            raise RuntimeError(f"成員 {user_id} 的更新仍在處理中")
        if nick is not MISSING:
            self._member_nicks[key] = nick
        if roles is not None:
            self._member_roles[key] = {str(role) for role in roles}

        listeners: list[asyncio.Task] = []
        self._member_updates[key] = listeners
        observed = asyncio.create_task(
            self.bot.wait_for("member_update", check=lambda before, after: (after.guild.id, after.id) == key)
        )
        try:
            async with asyncio.timeout(REPLY_TIMEOUT):
                payload = {**self._member_payload(guild, member), "guild_id": str(guild_id)}
                await self._dispatch("GUILD_MEMBER_UPDATE", payload)
                await observed
                # wait_for 在 dispatch 內就解除等待，監聽器排程完才會讓控制權回到這裡。
                await asyncio.gather(*listeners)
        finally:
            observed.cancel()
            self._member_updates.pop(key, None)

    async def _audit_log_entry(self, guild_id: int, action: int, user_id: int, target_id: int | None) -> None:
        await self._dispatch(
            "GUILD_AUDIT_LOG_ENTRY_CREATE",
            {
                "id": self._snowflake(),
                "guild_id": str(guild_id),
                "user_id": str(user_id),
                "target_id": None if target_id is None else str(target_id),
                "action_type": action,
                "changes": [],
            },
        )
        await self._settle()

    def _guild(self, guild_id: int) -> GuildSpec:
        return next(g for g in self.guilds if g.id == guild_id)

    def _author(self, guild: GuildSpec, user_id: int) -> tuple[dict, dict, int]:
        member = next(m for m in guild.members if m.id == user_id)
        return _user(member.id, member.name, member.bot), self._member_payload(guild, member), member.permissions

    async def _message_create(self, guild_id: int, channel_id: int, user_id: int, content: str) -> int:
        guild = self._guild(guild_id)
        author, member, _ = self._author(guild, user_id)
        member.pop("user", None)
        message_id = int(self._snowflake())
        done = asyncio.get_running_loop().create_future()
        self._message_done[message_id] = done
        mentions = [_user(m.id, m.name, m.bot) for m in guild.members if re.search(rf"<@!?{m.id}>", content)]
        await self._dispatch(
            "MESSAGE_CREATE",
            {
                "id": str(message_id),
                "channel_id": str(channel_id),
                "guild_id": str(guild_id),
                "author": author,
                "member": member,
                "content": content,
                "timestamp": _TIME,
                "edited_timestamp": None,
                "tts": False,
                "mention_everyone": False,
                "mentions": mentions,
                "mention_roles": [],
                "attachments": [],
                "embeds": [],
                "pinned": False,
                "type": 0,
                "flags": 0,
            },
        )
        try:
            await asyncio.wait_for(done, REPLY_TIMEOUT)
        finally:
            self._message_done.pop(message_id, None)
        return message_id

    def _dm_user(self, user_id: int) -> dict:
        for guild in self.guilds:
            for member in guild.members:
                if member.id == user_id:
                    return _user(member.id, member.name, member.bot)
        return _user(user_id, "DM User")

    def _interaction(self, guild_id: int | None, channel_id: int, user_id: int, kind: int, data: dict, **extra) -> dict:
        if guild_id is None:
            context = {"user": self._dm_user(user_id), "context": 1}
        else:
            _, member, bits = self._author(self._guild(guild_id), user_id)
            context = {
                "guild_id": str(guild_id),
                "member": {**member, "permissions": str(bits)},
                "guild_locale": "zh-TW",
                "context": 0,
            }
        interaction_id, token = self._snowflake(), f"tok{self._snowflake()}"
        self._token_to_interaction[token] = interaction_id
        self._channel_of_token[token] = str(channel_id)
        return {
            "id": interaction_id,
            "application_id": str(BOT_ID),
            "type": kind,
            "token": token,
            "version": 1,
            "channel_id": str(channel_id),
            "data": data,
            "app_permissions": str(Permissions.all().value),
            "locale": "zh-TW",
            "entitlements": [],
            "authorizing_integration_owners": {},
            **context,
            **extra,
        }

    async def _await_reply(self, interaction: dict) -> Reply:
        future = asyncio.get_running_loop().create_future()
        self._waiting[interaction["id"]] = future
        await self._dispatch("INTERACTION_CREATE", interaction)
        try:
            return await asyncio.wait_for(future, REPLY_TIMEOUT)
        except TimeoutError:
            raise TimeoutError(
                f"bot 在 {REPLY_TIMEOUT} 秒內沒有回覆互動 {interaction['data'].get('name') or interaction['data'].get('custom_id')}；"
                f"bot 發出的 REST：{[(c.method, c.path) for c in self.requests[-8:]]}"
            ) from None
        finally:
            self._waiting.pop(interaction["id"], None)

    def _command_data(self, name: str, guild_id: int | None, kind: int) -> dict:
        debug = self.bot.debug_guilds
        scope = debug[0] if debug else guild_id
        candidates = [
            command
            for command in self.bot.pending_application_commands
            if command.name == name and command.type == kind
        ]
        command = next((c for c in candidates if scope in (c.guild_ids or [])), None)
        command = command or next((c for c in candidates if c.guild_ids is None), None)
        if not candidates:
            raise LookupError(f"bot 沒有載入指令 {name}")
        data = {"id": str(command.id if command and command.id else BOT_ID), "name": name, "type": kind}
        if debug or (command and command.guild_ids):
            data["guild_id"] = str(scope)
        return data

    def _resolved_users(self, guild_id: int | None, user_ids: list[int]) -> dict:
        users, members = {}, {}
        for user_id in user_ids:
            if guild_id is None:
                users[str(user_id)] = self._dm_user(user_id)
            else:
                author, member, _ = self._author(self._guild(guild_id), user_id)
                member.pop("user")
                users[str(user_id)] = author
                members[str(user_id)] = member
        return {"users": users, **({"members": members} if members else {})}

    async def _command(
        self, guild_id: int | None, user_id: int, name: str, options: dict, channel_id: int | None
    ) -> Reply:
        words = name.split()
        if channel_id is None:
            channel_id = _DM_CHANNEL_ID if guild_id is None else self._guild(guild_id).channels[0].id
        data = self._command_data(words[0], guild_id, SlashCommand.type)
        leaf: list[dict] = [_option(k, v) for k, v in options.items()]
        for depth in range(len(words) - 1, 0, -1):
            leaf = [{"name": words[depth], "type": 1 if depth == len(words) - 1 else 2, "options": leaf}]
        data["options"] = leaf
        if user_ids := [value.id for value in options.values() if isinstance(value, UserOption)]:
            data["resolved"] = self._resolved_users(guild_id, user_ids)
        return await self._await_reply(self._interaction(guild_id, channel_id, user_id, 2, data))

    async def _autocomplete(
        self, guild_id: int, user_id: int, name: str, option: str, typed: str
    ) -> list[tuple[str, str]]:
        words = name.split()
        channel_id = self._guild(guild_id).channels[0].id
        data = self._command_data(words[0], guild_id, SlashCommand.type)
        leaf: list[dict] = [{**_option(option, typed), "focused": True}]
        for depth in range(len(words) - 1, 0, -1):
            leaf = [{"name": words[depth], "type": 1 if depth == len(words) - 1 else 2, "options": leaf}]
        data["options"] = leaf
        reply = await self._await_reply(self._interaction(guild_id, channel_id, user_id, 4, data))
        return [(choice["name"], choice["value"]) for choice in reply.raw["data"]["choices"]]

    async def _user_command(self, name: str, guild_id: int, channel_id: int, invoker_id: int, target_id: int) -> Reply:
        data = self._command_data(name, guild_id, UserCommand.type)
        data["target_id"] = str(target_id)
        data["resolved"] = self._resolved_users(guild_id, [target_id])
        return await self._await_reply(self._interaction(guild_id, channel_id, invoker_id, 2, data))

    async def _press(self, guild_id: int, channel_id: int, user_id: int, message_id: int, custom_id: str) -> Reply:
        message = self._messages.get(str(message_id)) or self._message(str(channel_id), {})
        data = {"custom_id": custom_id, "component_type": 2}
        return await self._await_reply(self._interaction(guild_id, channel_id, user_id, 3, data, message=message))


def _option(name: str, value: Any) -> dict:
    if isinstance(value, UserOption):
        return {"name": name, "type": 6, "value": str(value.id)}
    kind = 5 if isinstance(value, bool) else 4 if isinstance(value, int) else 3
    return {"name": name, "type": kind, "value": value}


def _only_local(base: str) -> None:
    """HTTP 層的保險：bot 的任何 Discord 請求若不是本機位址就直接失敗，不會連到真的 Discord。"""
    if getattr(HTTPClient.request, "_e2e_guard", False):
        return
    original = HTTPClient.request

    async def guarded(self, route, *args, **kwargs):
        if not route.url.startswith("http://127.0.0.1:"):
            raise RuntimeError(f"E2E 禁止連到非本機位址：{route.url}")
        return await original(self, route, *args, **kwargs)

    guarded._e2e_guard = True  # pyright: ignore[reportFunctionMemberAccess]
    HTTPClient.request = guarded  # pyright: ignore[reportAttributeAccessIssue]
