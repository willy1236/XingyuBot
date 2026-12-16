"""伺服器管理後台 R-03：把反應身分組掛到 bot 既有的訊息（候選清單、解析連結、POST target.kind=existing）。"""

from __future__ import annotations

import discord
import pytest

from starlib.message_content import MessageContent, from_json
from tests.helpers.dashboard_auth import FRONTEND
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.reaction_roles.dashboard_helpers import ROLE_OK
from tests.reaction_roles.write_helpers import (
    URL,
    FakeMessage,
    btn,
    client,  # noqa: F401  (fixture)
    seed,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")

OTHER = 777  # 不是 bot 的作者
ROLE_MISSING = 3999  # 不存在的身分組


def put_message(client, mid: int, **kwargs) -> FakeMessage:
    m = FakeMessage(mid, kwargs.pop("content", "公告"), **kwargs)
    client.guild.channel.messages[mid] = m
    return m


def seed_registered(client, mid: int) -> FakeMessage:
    return seed(
        client,
        mid,
        [btn(ROLE_OK)],
        content=MessageContent(content="已掛"),
        message=FakeMessage(mid, "已掛", components=[object()]),
    )


def link(mid: int, channel: int = 501, guild: int = GUILD_ID) -> str:
    return f"https://discord.com/channels/{guild}/{channel}/{mid}"


def candidates(client, channel: int = 501):
    return client.get(f"{URL}/candidates", params={"channel_id": channel})


def resolve(client, text: str):
    return client.get(f"{URL}/resolve", params={"link": text})


def attach(client, mid: int, buttons: list[dict], message: dict | None = None, channel: int = 501):
    return client.post(
        URL,
        json={
            "target": {"kind": "existing", "channel_id": str(channel), "message_id": str(mid)},
            "message": message,
            "buttons": buttons,
        },
        headers={"Origin": FRONTEND},
    )


def embed_message(mid: int, n: int = 1, **kwargs) -> FakeMessage:
    embeds = [discord.Embed(title=f"標題{i}", description="內文") for i in range(n)]
    return FakeMessage(mid, "", embeds=embeds, **kwargs)


# ====== GET /candidates ======


# ====== GET /resolve ======
class TestResolve:
    def test_other_guild(self, client):
        put_message(client, 30)
        r = resolve(client, link(30, guild=GUILD_ID + 1))
        assert r.status_code == 400 and r.json()["error"] == "wrong_guild"


# ====== POST target.kind=existing ======
class TestAttach:
    def test_edits_original_message_and_records_content(self, client):
        m = embed_message(30)
        client.guild.channel.messages[30] = m
        content = {"content": "新字", "embed": {"title": "新標題"}}
        r = attach(client, 30, [btn(ROLE_OK, "活動")], content)
        assert r.status_code == 200, r.text
        assert r.json() == {"message_id": "30", "jump_url": m.jump_url}
        assert client.guild.channel.sent == []  # 沒有發新訊息
        assert m.content == "新字" and m.embeds[0].title == "新標題"
        assert m.edits[-1]["view"].children[0].label == "活動"
        assert client.bot.views[0][0] == 30
        record = client.repo.messages[30]
        assert (record["guild_id"], record["channel_id"]) == (GUILD_ID, 501)
        assert from_json(record["content_json"]).content == "新字"

    def test_content_unchanged_when_message_omitted(self, client):
        m = put_message(client, 30, content="原文")
        r = attach(client, 30, [btn(ROLE_OK)], None)
        assert r.status_code == 200, r.text
        assert m.content == "原文"
        assert from_json(client.repo.messages[30]["content_json"]).content == "原文"

    def test_locked_content_only_buttons_and_json_null(self, client):
        m = embed_message(30, n=2)
        client.guild.channel.messages[30] = m
        r = attach(client, 30, [btn(ROLE_OK)], None)
        assert r.status_code == 200, r.text
        assert set(m.edits[-1]) == {"view"}  # 不動內容
        assert len(m.embeds) == 2
        assert client.repo.messages[30]["content_json"] is None

    def test_locked_content_with_message_400(self, client):
        client.guild.channel.messages[30] = embed_message(30, n=2)
        r = attach(client, 30, [btn(ROLE_OK)], {"content": "改", "embed": None})
        assert r.status_code == 400
        assert r.json() == {"error": "content_locked", "reason": "multiple_embeds"}
        assert 30 not in client.repo.messages

    def test_already_reaction_role_rejected(self, client):
        seed_registered(client, 20)
        r = attach(client, 20, [btn(ROLE_OK)])
        assert r.status_code == 400
        assert r.json()["error"] == "already_reaction_role" and r.json()["message_id"] == "20"

    def test_channel_not_in_guild(self, client):
        r = attach(client, 30, [btn(ROLE_OK)], channel=999)
        assert r.status_code == 400 and r.json()["error"] == "wrong_guild"

    def test_db_failure_restores_message_without_buttons(self, client):
        m = put_message(client, 30, content="原文")
        client.repo.fail_replace = True
        r = attach(client, 30, [btn(ROLE_OK)], {"content": "新字", "embed": None})
        assert r.status_code == 500 and r.json()["error"] == "save_failed"
        assert m.content == "原文"
        assert m.edits[-1]["view"] is None
