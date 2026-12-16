"""伺服器管理後台 T-08：測試通知的發送、冷卻與一覽的冷卻欄位。"""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from starlib import sclient
from starlib.database import NotifyChannelType as T
from starServer.dashboard import notifies, notify_cooldown, test_notify
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID, NO_SEND_CHANNEL, OK_CHANNEL, OK_ROLE, fake_bot, fake_guild

pytestmark = pytest.mark.usefixtures("dashboard_env")


class Sent:
    def __init__(self):
        self.calls: list[tuple[str, list, discord.AllowedMentions]] = []
        self.error: Exception | None = None

    async def send(self, content, *, embeds, allowed_mentions):
        if self.error is not None:
            raise self.error
        self.calls.append((content, embeds, allowed_mentions))


@pytest.fixture(autouse=True)
def clean_cooldown():
    notify_cooldown._state.clear()
    yield
    notify_cooldown._state.clear()


class TestCooldown:
    def test_acquire_commit_release(self):
        notify_cooldown.acquire("k")
        assert notify_cooldown.remaining("k") == notify_cooldown.PENDING_RETRY_SECONDS
        notify_cooldown.release("k")  # 失敗：不計入冷卻
        assert notify_cooldown.remaining("k") == 0
        notify_cooldown.acquire("k")
        notify_cooldown.commit("k")
        assert 59 <= notify_cooldown.remaining("k") <= 60


class TestEndpoint:
    @pytest.fixture
    def sent(self) -> Sent:
        return Sent()

    @pytest.fixture
    def client(self, discord_env, repo, dashboard_env, monkeypatch, sent) -> TestClient:
        make_session(repo)
        discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        for mod in (test_notify, notifies):
            monkeypatch.setattr(mod, "sqldb", repo)
        guild = fake_guild()
        guild.name = "測試伺服器"
        guild.get_member = lambda uid: None
        member = SimpleNamespace(mention=f"<@{USER_ID}>", name="tester", discriminator="0", display_name="tester")

        async def fetch_member(uid):
            if uid == int(USER_ID):
                return member
            raise discord.HTTPException(SimpleNamespace(status=404, reason="x"), "unknown member")

        guild.fetch_member = fetch_member
        for cid in (OK_CHANNEL, NO_SEND_CHANNEL, 15):
            guild.get_channel(cid).send = sent.send
        monkeypatch.setattr(sclient, "bot", fake_bot(guild))
        c = TestClient(make_app(), base_url="https://testserver", follow_redirects=False)
        c.cookies.set("dashboard_session", "sid")
        c.repo = repo  # pyright: ignore[reportAttributeAccessIssue]
        return c

    def post(self, client, **body):
        return client.post(f"/dashboard/guilds/{GUILD_ID}/notifies/test", json=body, headers={"Origin": FRONTEND})

    def test_channel_sends_marked_message_without_pinging(self, client, sent):
        client.repo.add_notify_channel(GUILD_ID, T.MajorQuakeNotifications, OK_CHANNEL, OK_ROLE)
        res = self.post(client, kind="channel", notify_type="channel:3")
        assert res.status_code == 200
        content, embeds, mentions = sent.calls[0]
        assert content == f"{test_notify.TEST_LABEL}\n顯著有感地震報告 <@&{OK_ROLE}>"
        assert len(embeds) == 1
        assert mentions.everyone is False and mentions.roles is False and mentions.users is False

    def test_not_configured_is_conflict_deleted(self, client):
        res = self.post(client, kind="channel", notify_type="channel:1")
        assert res.status_code == 409 and res.json()["deleted"] is True

    def test_cooldown_blocks_second_press_and_shows_in_list(self, client, sent):
        client.repo.add_notify_channel(GUILD_ID, T.JoinLog, OK_CHANNEL)
        assert self.post(client, kind="channel", notify_type="channel:6").status_code == 200
        res = self.post(client, kind="channel", notify_type="channel:6")
        assert res.status_code == 429
        assert res.json()["error"] == "cooldown" and 1 <= res.json()["retry_after"] <= 60
        assert len(sent.calls) == 1
        items = client.get(f"/dashboard/guilds/{GUILD_ID}/notifies").json()["channel_notifies"]
        assert items[0]["testable"] is True and 1 <= items[0]["cooldown"] <= 60

    def test_pending_blocks_concurrent_press(self, client, sent):
        client.repo.add_notify_channel(GUILD_ID, T.JoinLog, OK_CHANNEL)
        notify_cooldown.acquire(notify_cooldown.cooldown_key(GUILD_ID, "channel:6", None))  # 另一個請求正在發送
        res = self.post(client, kind="channel", notify_type="channel:6")
        assert (res.status_code, res.json()) == (
            429,
            {"error": "cooldown", "retry_after": notify_cooldown.PENDING_RETRY_SECONDS},
        )
        assert sent.calls == []

    def test_unexpected_error_releases_placeholder(self, client, sent):
        client.repo.add_notify_channel(GUILD_ID, T.JoinLog, OK_CHANNEL)
        sent.error = RuntimeError("boom")
        assert self.post(client, kind="channel", notify_type="channel:6").status_code == 500
        assert notify_cooldown.remaining(notify_cooldown.cooldown_key(GUILD_ID, "channel:6", None)) == 0

    def test_no_permission(self, client, discord_env):
        discord_env.guilds = []
        client.repo.add_notify_channel(GUILD_ID, T.JoinLog, OK_CHANNEL)
        res = self.post(client, kind="channel", notify_type="channel:6")
        assert res.status_code == 403


async def _none():
    return None
