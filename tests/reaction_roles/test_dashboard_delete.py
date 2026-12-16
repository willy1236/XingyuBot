"""伺服器管理後台 R-04：刪除、失效處理與重新發送（假 Discord；端點用假 repository，repository 與 bot 啟動載入用真實 DB／假 bot）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from starlib.database import ReactionRoleOption
from starlib.message_content import MessageContent
from tests.helpers.dashboard_auth import FRONTEND
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.reaction_roles.dashboard_helpers import ROLE_ABOVE, ROLE_GONE, ROLE_OK
from tests.reaction_roles.write_helpers import (
    EMOJI_GONE,
    ROLE_B,
    URL,
    FakeRepo,
    btn,
    original,
    seed,
)
from tests.reaction_roles.write_helpers import client as base_client  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("dashboard_env")

R_GUILD = 8_810_000_000_000_001
R_CHANNEL = 8_810_000_000_000_002


class DeleteRepo(FakeRepo):
    def __init__(self):
        super().__init__()
        self.fail_delete = False
        self.moves: list[tuple] = []
        self.fail_move = False

    def delete_reaction_role_message(self, message_id: int):
        if self.fail_delete:
            raise RuntimeError("db down")
        self.messages.pop(message_id, None)

    def move_reaction_role_message(self, old_id, new_channel_id, new_id, content_json=None, keep_role_ids=None):
        self.moves.append((old_id, new_channel_id, new_id, content_json, keep_role_ids))
        if self.fail_move:
            raise RuntimeError("db down")
        m = self.messages.pop(old_id, None)
        if m is None:
            return False
        m["channel_id"] = new_channel_id
        if content_json is not None:
            m["content_json"] = content_json
        if keep_role_ids is not None:
            by_role = {b["role_id"]: b for b in m["buttons"]}
            m["buttons"] = [by_role[r] for r in keep_role_ids]
        self.messages[new_id] = m
        return True


@pytest.fixture
def client(base_client, monkeypatch):
    from starServer.dashboard import reaction_roles

    fake = DeleteRepo()
    monkeypatch.setattr(reaction_roles, "sqldb", fake)
    base_client.repo = fake
    return base_client


def delete(client, mid: int, mode: str = "delete_message", orig: dict | None = None):
    return client.request(
        "DELETE",
        f"{URL}/{mid}",
        json={"mode": mode, "original": orig or original(client, mid)},
        headers={"Origin": FRONTEND},
    )


def resend(client, mid: int, channel: int | str | None = 502, message: dict | None = None):
    body: dict = {"message": message}
    if channel is not None:
        body["channel_id"] = str(channel)
    return client.post(f"{URL}/{mid}/resend", json=body, headers={"Origin": FRONTEND})


def drop_message(client, mid: int):
    """模擬 Discord 上訊息已被刪除。"""
    del client.guild.channel.messages[mid]


# ====== DELETE ======
class TestDelete:
    def test_delete_message_mode_deletes_message_and_record(self, client):
        message = seed(client, 900, [btn(ROLE_OK)], content=MessageContent(content="歡迎"))
        r = delete(client, 900, "delete_message")
        assert r.status_code == 200 and r.json() == {"deleted": True}
        assert message.deleted is True
        assert 900 not in client.repo.messages

    def test_remove_buttons_mode_keeps_message(self, client):
        message = seed(client, 900, [btn(ROLE_OK)], content=MessageContent(content="歡迎"))
        r = delete(client, 900, "remove_buttons")
        assert r.status_code == 200
        assert message.deleted is False
        assert message.edits == [{"view": None}]
        assert 900 not in client.repo.messages

    @pytest.mark.parametrize("mode", ["delete_message"])
    def test_unavailable_changes_nothing(self, client, mode):
        """unavailable 時頻道快取是空的：只刪紀錄會留下仍可按的訊息"""
        message = seed(client, 900, [btn(ROLE_OK)], content=MessageContent(content="歡迎"))
        orig = original(client, 900)
        client.guild.unavailable = True
        r = delete(client, 900, mode, orig)
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert message.deleted is False and message.edits == []
        assert 900 in client.repo.messages

    def test_conflict_when_buttons_changed(self, client):
        message = seed(client, 900, [btn(ROLE_OK, "活動")], content=MessageContent(content="歡迎"))
        orig = original(client, 900)
        client.repo.messages[900]["buttons"][0]["title"] = "別人改的"
        r = delete(client, 900, "delete_message", orig)
        assert r.status_code == 409
        body = r.json()
        assert body["error"] == "conflict" and body["deleted"] is False
        assert body["current"]["buttons"][0]["title"] == "別人改的"
        assert message.deleted is False and 900 in client.repo.messages

    def test_other_guild_record_is_treated_as_missing(self, client):
        seed(client, 900, [btn(ROLE_OK)], content=MessageContent(content="歡迎"))
        orig = original(client, 900)
        client.repo.messages[900]["guild_id"] = GUILD_ID + 1
        assert delete(client, 900, "delete_message", orig).status_code == 409
        assert 900 in client.repo.messages


# ====== POST /{message_id}/resend ======
CONTENT = MessageContent(content="歡迎來領身分組")


class TestResend:
    def seed_gone(self, client, buttons=None, content=CONTENT, mid: int = 900):
        seed(client, mid, buttons or [btn(ROLE_OK, "活動"), btn(ROLE_B, "遊戲")], content=content)
        drop_message(client, mid)

    def test_resend_to_other_channel_moves_record(self, client):
        self.seed_gone(client)
        r = resend(client, 900, 502)
        assert r.status_code == 200
        body = r.json()
        new_id = int(body["message_id"])
        assert body["channel_id"] == "502" and body["skipped"] == []
        sent = client.guild.other_channel.sent[0]
        assert sent.id == new_id and sent.content == "歡迎來領身分組"
        assert client.repo.moves == [(900, 502, new_id, None, [ROLE_OK, ROLE_B])]
        assert 900 not in client.repo.messages
        assert client.repo.messages[new_id]["channel_id"] == 502
        assert [m for m, _ in client.bot.views] == [new_id]
        # 新訊息帶 view，按鈕的 custom_id 指向新訊息
        assert sent.edits and sent.edits[0]["view"] is not None
        ids = [c.custom_id for c in sent.edits[0]["view"].children]
        assert all(str(new_id) in i for i in ids)

    def test_skips_invalid_buttons_and_reports_them(self, client):
        self.seed_gone(
            client,
            [btn(ROLE_OK, "活動"), btn(ROLE_GONE, "已刪除"), btn(ROLE_ABOVE, "太高"), btn(ROLE_B, "遊戲", EMOJI_GONE)],
        )
        r = resend(client, 900, 502)
        assert r.status_code == 200
        skipped = r.json()["skipped"]
        assert [(s["role_id"], s["title"]) for s in skipped] == [
            (str(ROLE_GONE), "已刪除"),
            (str(ROLE_ABOVE), "太高"),
            (str(ROLE_B), "遊戲"),
        ]
        assert all(s["reason"] for s in skipped)
        new_id = int(r.json()["message_id"])
        assert client.repo.moves[0][4] == [ROLE_OK]
        sent = client.guild.other_channel.sent[0]
        assert [c.label for c in sent.edits[0]["view"].children] == ["活動"]
        assert [b["role_id"] for b in client.repo.messages[new_id]["buttons"]] == [ROLE_OK]

    def test_unavailable_does_not_resend_or_move(self, client):
        """unavailable 時頻道快取是空的，會誤判原訊息已刪除而重複發送並搬走紀錄"""
        seed(client, 900, [btn(ROLE_OK)], content=CONTENT)
        client.guild.unavailable = True
        r = resend(client, 900, 502)
        assert (r.status_code, r.json()["error"]) == (503, "guild_unavailable")
        assert client.guild.other_channel.sent == [] and client.repo.moves == []
        assert 900 in client.repo.messages

    def test_message_still_exists_rejected(self, client):
        seed(client, 900, [btn(ROLE_OK)], content=CONTENT)
        r = resend(client, 900, 502)
        assert r.status_code == 400 and r.json()["error"] == "message_exists"
        assert client.guild.other_channel.sent == [] and 900 in client.repo.messages

    def test_record_removed_concurrently_deletes_new_message(self, client):
        self.seed_gone(client)
        original_move = client.repo.move_reaction_role_message

        def removed_first(*args, **kwargs):
            client.repo.messages.pop(900)  # 另一位管理員先移除了紀錄
            return original_move(*args, **kwargs)

        client.repo.move_reaction_role_message = removed_first
        r = resend(client, 900, 502)
        assert r.status_code == 409
        assert r.json()["error"] == "conflict" and r.json()["deleted"] is True
        assert client.guild.other_channel.sent[0].deleted is True
        assert client.repo.messages == {}

    def test_target_channel_must_be_text_channel_of_guild(self, client):
        self.seed_gone(client)
        r = resend(client, 900, 999999)
        assert r.status_code == 400 and r.json()["fields"][0]["path"] == "channel_id"


# ====== repository：move_reaction_role_message（真實 PostgreSQL）======
def option(mid: int, rid: int, title: str = "t", position: int = 0) -> ReactionRoleOption:
    return ReactionRoleOption(
        message_id=mid, role_id=rid, title=title, description=None, emoji=None, style=1, position=position
    )


class TestMoveRepository:
    def test_moves_message_and_options_in_one_transaction(self, repo):
        old, new = 8_810_000_000_000_100, 8_810_000_000_000_101
        repo.replace_reaction_role_message(
            R_GUILD, R_CHANNEL, old, "舊內容", [option(old, 1, "a"), option(old, 2, "b"), option(old, 3, "c")]
        )
        assert repo.move_reaction_role_message(old, R_CHANNEL + 1, new) is True
        assert repo.get_reaction_role_snapshot(old) is None
        assert repo.get_reaction_roles_by_message(old) == []
        snap = repo.get_reaction_role_snapshot(new)
        assert snap["channel_id"] == R_CHANNEL + 1 and snap["guild_id"] == R_GUILD
        assert snap["content_json"] == "舊內容"
        assert [(b["role_id"], b["title"]) for b in snap["buttons"]] == [(1, "a"), (2, "b"), (3, "c")]

    def test_atomic_when_new_id_collides(self, repo):
        old, taken = 8_810_000_000_000_500, 8_810_000_000_000_501
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, old, "a", [option(old, 1), option(old, 2)])
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, taken, "b", [option(taken, 1)])
        with pytest.raises(Exception):  # noqa: B017  新 message_id 與既有紀錄的主鍵衝突
            repo.move_reaction_role_message(old, R_CHANNEL, taken, None, [1])
        snap = repo.get_reaction_role_snapshot(old)
        assert snap is not None and [b["role_id"] for b in snap["buttons"]] == [1, 2]
        assert repo.get_reaction_role_snapshot(taken)["content_json"] == "b"


# ====== bot 啟動載入（bot_event.load_reaction_role_views）======
class LoaderChannel:
    def __init__(self, messages: dict[int, object], error: Exception | None = None):
        self.messages = messages
        self.error = error

    async def fetch_message(self, mid: int):
        if self.error is not None:
            raise self.error
        if mid not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return self.messages[mid]


class LoaderBot:
    def __init__(self, channels: dict[int, LoaderChannel]):
        self.channels = channels
        self.views: list[tuple[int, object]] = []

    def get_channel(self, cid: int):
        return self.channels.get(cid)

    def add_view(self, view, message_id=None):
        self.views.append((message_id, view))


class LoaderRepo:
    def __init__(self, rows: list[tuple[int, int, str | None]]):
        self.rows = [SimpleNamespace(channel_id=c, message_id=m, content_json=j) for c, m, j in rows]
        self.deleted: list[int] = []
        self.saved: dict[int, str] = {}

    def get_reaction_role_message_all(self):
        return self.rows

    def get_reaction_roles_by_message(self, mid: int):
        return [option(mid, 1, "a")]

    def delete_reaction_role_message(self, mid: int):
        self.deleted.append(mid)

    def set_reaction_role_content(self, mid: int, content_json: str):
        self.saved[mid] = content_json
        return True


class _Channel(discord.abc.Messageable):
    """讓 `isinstance(channel, discord.abc.Messageable)` 成立的假頻道。"""

    def __init__(self, inner: LoaderChannel):
        self._inner = inner

    async def _get_channel(self):  # pragma: no cover
        raise NotImplementedError

    async def fetch_message(self, mid: int):
        return await self._inner.fetch_message(mid)


def run_loader(rows, channels):
    from starDiscord.cmds import bot_event

    bot = LoaderBot({cid: _Channel(ch) for cid, ch in channels.items()})
    repo = LoaderRepo(rows)

    async def _no_sleep(_):
        return None

    original_sleep = bot_event.asyncio.sleep
    bot_event.asyncio.sleep = _no_sleep  # pyright: ignore[reportAttributeAccessIssue]
    try:
        asyncio.run(bot_event.load_reaction_role_views(bot, repo))
    finally:
        bot_event.asyncio.sleep = original_sleep
    return bot, repo


def discord_message(mid: int, content: str = "", embeds=(), attachments=()):
    return SimpleNamespace(id=mid, content=content, embeds=list(embeds), attachments=list(attachments))


class TestBotEventLoader:
    def test_channel_gone_skips_view_keeps_record(self):
        bot, repo = run_loader([(1, 10, None)], {})
        assert bot.views == [] and repo.deleted == []

    def test_message_gone_skips_view_keeps_record(self):
        bot, repo = run_loader([(1, 10, None)], {1: LoaderChannel({})})
        assert bot.views == [] and repo.deleted == [] and repo.saved == {}

    def test_does_not_overwrite_existing_content_json(self):
        bot, repo = run_loader([(1, 10, '{"content": "舊"}')], {1: LoaderChannel({10: discord_message(10, "新")})})
        assert repo.saved == {}

    def test_multiple_embeds_stay_null(self):
        embeds = [discord.Embed(title="一"), discord.Embed(title="二")]
        bot, repo = run_loader([(1, 10, None)], {1: LoaderChannel({10: discord_message(10, "", embeds)})})
        assert repo.saved == {} and [m for m, _ in bot.views] == [10]
