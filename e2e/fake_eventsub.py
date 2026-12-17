"""替代 Twitch 的 EventSub 訂閱服務，向真正的 SDK webhook 發送簽章請求。"""

import asyncio
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Condition
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from aiohttp import ClientSession, ClientTimeout, web

from e2e.context import Failure


@dataclass(frozen=True)
class _Subscription:
    callback: str
    secret: str
    details: dict

    def packet(self, message_type: str, message_id: str, payload: dict, valid: bool = True) -> tuple[bytes, dict]:
        stamp = datetime.now(UTC).isoformat()
        details = {**self.details, "status": "enabled"} if message_type == "notification" else self.details
        content = json.dumps({"subscription": details, **payload}, ensure_ascii=False).encode()
        digest = hmac.digest(self.secret.encode(), message_id.encode() + stamp.encode() + content, "sha256").hex()
        return content, {
            "Content-Type": "application/json",
            "Twitch-Eventsub-Message-Id": message_id,
            "Twitch-Eventsub-Message-Timestamp": stamp,
            "Twitch-Eventsub-Message-Signature": f"sha256={digest if valid else '0' * 64}",
            "Twitch-Eventsub-Message-Type": message_type,
            "Twitch-Eventsub-Subscription-Type": self.details["type"],
            "Twitch-Eventsub-Subscription-Version": self.details["version"],
        }


class FakeEventSub:
    def __init__(self, topics: dict[int, str]):
        self._topics = topics
        self._condition = Condition()
        self._confirmed: dict[tuple[int, str], _Subscription] = {}
        self._errors: dict[tuple[int, str], str] = {}
        self._tasks: set[asyncio.Task] = set()

    def deliver(
        self, channel: int, topic: str, event: dict, *, message_id: str | None = None, valid: bool = True
    ) -> int:
        key = (channel, topic)
        with self._condition:
            self._condition.wait_for(lambda: key in self._confirmed or key in self._errors, 20)
            if key not in self._confirmed:
                reason = self._errors.get(key, "20 秒内未完成 callback 驗證")
                raise Failure(f"EventSub 訂閱 {topic}（{channel}）：{reason}")
            subscription = self._confirmed[key]
        content, headers = subscription.packet("notification", message_id or str(uuid4()), {"event": event}, valid)
        return httpx.post(
            subscription.callback, content=content, headers=headers, timeout=5, trust_env=False
        ).status_code

    def subscribe(self, body: dict) -> web.Response:
        topic, condition = body["type"], body["condition"]
        channel = int(condition.get("broadcaster_user_id") or condition.get("to_broadcaster_user_id") or 0)
        if self._topics.get(channel) != topic:
            return web.json_response(
                {"error": "Forbidden", "message": "This topic is outside the scenario"}, status=403
            )
        transport = body["transport"]
        callback = urlsplit(transport["callback"])
        if callback.hostname != "127.0.0.1" or not callback.port or callback.path != "/callback":
            return web.json_response({"error": "Bad Request", "message": "Expected a local callback"}, status=400)
        details = {
            "id": str(uuid4()),
            "type": topic,
            "version": body["version"],
            "status": "webhook_callback_verification_pending",
            "condition": condition,
            "transport": {"method": "webhook", "callback": transport["callback"]},
            "created_at": datetime.now(UTC).isoformat(),
            "cost": 1,
        }
        subscription = _Subscription(f"http://127.0.0.1:{callback.port}/callback", transport["secret"], details)
        task = asyncio.create_task(self._confirm((channel, topic), subscription))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return web.json_response({"data": [details], "total": 1, "total_cost": 1, "max_total_cost": 10000}, status=202)

    async def _confirm(self, key: tuple[int, str], subscription: _Subscription) -> None:
        challenge = str(uuid4())
        content, headers = subscription.packet("webhook_callback_verification", str(uuid4()), {"challenge": challenge})
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=5)) as client,
                client.post(subscription.callback, data=content, headers=headers, allow_redirects=False) as response,
            ):
                if response.status != 200 or await response.text() != challenge:
                    raise Failure(f"callback challenge 未被接受（HTTP {response.status}）")
        except Exception as exc:  # noqa: BLE001 傳回等待訂閱的情境
            with self._condition:
                self._errors[key] = str(exc)
                self._condition.notify_all()
        else:
            with self._condition:
                self._confirmed[key] = subscription
                self._condition.notify_all()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
