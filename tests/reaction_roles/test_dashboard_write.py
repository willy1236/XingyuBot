"""伺服器管理後台 R-02：發新的反應身分組訊息、編輯按鈕與內容（假 Discord；端點用假 repository，repository 本身用真實 PostgreSQL）。"""

from __future__ import annotations

import discord
import pytest

from starlib.database import ReactionRoleMessage, ReactionRoleOption
from starlib.message_content import EmbedContent, MessageContent, from_json
from tests.helpers.dashboard_auth import FRONTEND
from tests.helpers.dashboard_guilds import MANAGE_CHANNELS, g
from tests.helpers.dashboard_notifies import GUILD_ID
from tests.reaction_roles.dashboard_helpers import (
    EVERYONE,
    ROLE_ABOVE,
    ROLE_GONE,
    ROLE_MANAGED,
    ROLE_OK,
)
from tests.reaction_roles.write_helpers import (
    ACTOR_ID,
    EMOJI_OK,
    ROLE_ADMIN,
    ROLE_B,
    ROLE_HIGH,
    TEXT,
    URL,
    FakeMessage,
    btn,
    client,  # noqa: F401  (fixture)
    fields,
    original,
    seed,
)

pytestmark = pytest.mark.usefixtures("dashboard_env")


def put(client, mid: int, buttons: list[dict], message: dict | None = TEXT, orig: dict | None = None):
    return client.put(
        f"{URL}/{mid}",
        json={"message": message, "buttons": buttons, "original": orig or original(client, mid)},
        headers={"Origin": FRONTEND},
    )


def post(client, buttons: list[dict], message: dict = TEXT, channel: int | str = 501):
    return client.post(
        URL,
        json={"target": {"kind": "new", "channel_id": str(channel)}, "message": message, "buttons": buttons},
        headers={"Origin": FRONTEND},
    )


# ====== GET /options ======


# ====== GET /{message_id} ======
class TestDetail:
    def test_not_found_or_other_guild(self, client):
        assert client.get(f"{URL}/12345").status_code == 404
        seed(client, 900, [btn(ROLE_OK)], content=MessageContent(content="x"))
        client.repo.messages[900]["guild_id"] = GUILD_ID + 1
        assert client.get(f"{URL}/900").status_code == 404


# ====== POST ======
class TestCreate:
    def test_creates_message_view_and_record(self, client):
        embed = MessageContent(content="歡迎", embed=EmbedContent(title="選身分組", description="按一下取得"))
        r = post(
            client,
            [btn(ROLE_OK, "活動", "🎉"), btn(ROLE_B, "遊戲", EMOJI_OK, 3), btn(ROLE_ADMIN, "管理", None, None)],
            embed.model_dump(),
        )
        assert r.status_code == 200, r.text
        [sent] = client.guild.channel.sent
        assert r.json() == {"message_id": str(sent.id), "jump_url": sent.jump_url}
        assert sent.content == "歡迎" and sent.embeds[0].title == "選身分組"
        assert client.guild.channel.send_kwargs[0]["allowed_mentions"].everyone is False

        [(view_message_id, view)] = client.bot.views
        assert view_message_id == sent.id
        assert [c.custom_id for c in view.children] == [
            f"ReactionRole_{sent.id}_{rid}" for rid in (ROLE_OK, ROLE_B, ROLE_ADMIN)
        ]
        assert [c.label for c in view.children] == ["活動", "遊戲", "管理"]
        assert sent.edits[-1]["view"] is view

        record = client.repo.messages[sent.id]
        assert (record["guild_id"], record["channel_id"]) == (GUILD_ID, 501)
        assert from_json(record["content_json"]) == embed
        assert record["buttons"] == [
            {"role_id": ROLE_OK, "title": "活動", "emoji": "🎉", "style": 1},
            {"role_id": ROLE_B, "title": "遊戲", "emoji": EMOJI_OK, "style": 3},
            {"role_id": ROLE_ADMIN, "title": "管理", "emoji": None, "style": None},
        ]

    @pytest.mark.parametrize("role", [ROLE_ABOVE, EVERYONE])
    def test_bot_cannot_assign(self, client, role):
        r = post(client, [btn(role)])
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_request"
        assert fields(r)[0][0] == "buttons.0.role_id"
        assert client.guild.channel.sent == []

    def test_operator_rank(self, client):
        r = post(client, [btn(ROLE_HIGH)])
        assert r.status_code == 400
        assert "低於你最高身分組" in fields(r)[0][1]
        assert client.guild.channel.sent == []

    def test_owner_only_limited_by_bot_rank(self, client):
        client.guild.owner_id = ACTOR_ID
        assert post(client, [btn(ROLE_HIGH)]).status_code == 200
        r = post(client, [btn(ROLE_ABOVE)])
        assert r.status_code == 400
        assert "不低於我的最高身分組" in fields(r)[0][1]

    def test_channel_must_be_guild_text_channel(self, client):
        assert post(client, [btn(ROLE_OK)], channel=999).status_code == 400
        assert post(client, [btn(ROLE_OK)], channel="abc").status_code == 400

    def test_db_failure_deletes_sent_message(self, client):
        client.repo.fail_replace = True
        r = post(client, [btn(ROLE_OK)])
        assert r.status_code == 500
        assert r.json()["error"] == "save_failed"
        assert client.guild.channel.sent[0].deleted is True
        assert client.repo.messages == {}

    def test_requires_manage_roles(self, client):
        client.discord_env.guilds = [g(str(GUILD_ID), "guild", MANAGE_CHANNELS)]
        assert post(client, [btn(ROLE_OK)]).status_code == 403
        assert client.guild.channel.sent == []


# ====== PUT ======
OLD = MessageContent(content="舊內容")


class TestUpdate:
    def test_updates_message_buttons_and_record(self, client):
        message = seed(client, 900, [btn(ROLE_OK, "活動"), btn(ROLE_B, "遊戲")], content=OLD)
        new = {"content": "新內容", "embed": {"title": "新標題"}}
        r = put(client, 900, [btn(ROLE_B, "遊戲"), btn(ROLE_OK, "活動改"), btn(ROLE_ADMIN, "新增")], new)
        assert r.status_code == 200, r.text
        assert message.content == "新內容" and message.embeds[0].title == "新標題"
        view = message.edits[-1]["view"]
        assert [c.custom_id for c in view.children] == [
            f"ReactionRole_900_{rid}" for rid in (ROLE_B, ROLE_OK, ROLE_ADMIN)
        ]
        assert client.bot.views[-1] == (900, view)
        record = client.repo.messages[900]
        assert [b["role_id"] for b in record["buttons"]] == [ROLE_B, ROLE_OK, ROLE_ADMIN]
        assert from_json(record["content_json"]).embed.title == "新標題"
        assert r.json()["content_json"] == record["content_json"]
        assert [b["title"] for b in r.json()["buttons"]] == ["遊戲", "活動改", "新增"]

    def test_new_button_checks_apply(self, client):
        seed(client, 900, [btn(ROLE_OK)], content=OLD)
        for role in (ROLE_ABOVE, ROLE_MANAGED, EVERYONE, ROLE_GONE, ROLE_HIGH):
            r = put(client, 900, [btn(ROLE_OK), btn(role, "新")])
            assert r.status_code == 400, role
            assert fields(r)[0][0] == "buttons.1.role_id"
        assert put(client, 900, [btn(ROLE_OK), btn(ROLE_ADMIN, "危險")]).status_code == 200

    # --- 衝突 ---

    def test_conflict_on_buttons(self, client):
        message = seed(client, 900, [btn(ROLE_OK)], content=OLD)
        stale = original(client, 900)
        client.repo.messages[900]["buttons"].append({"role_id": ROLE_B, "title": "別人加的", "emoji": None, "style": 1})
        r = put(client, 900, [btn(ROLE_OK)], orig=stale)
        assert r.status_code == 409
        assert [b["title"] for b in r.json()["current"]["buttons"]] == ["按鈕", "別人加的"]
        assert message.edits == []

    def test_same_values_round_trip_no_conflict(self, client):
        seed(client, 900, [btn(ROLE_OK, "活動", "🎉", None)], content=OLD)
        assert put(client, 900, [btn(ROLE_OK, "活動", "🎉", None)]).status_code == 200

    # --- 失敗處理 ---
    def test_db_failure_restores_message(self, client):
        embed = discord.Embed(title="舊標題")
        message = seed(client, 900, [btn(ROLE_OK, "活動")], content=OLD, message=FakeMessage(900, "舊內容", [embed]))
        client.repo.fail_replace = True
        r = put(client, 900, [btn(ROLE_B, "換掉")], {"content": "新內容", "embed": None})
        assert r.status_code == 500 and r.json()["error"] == "save_failed"
        assert len(message.edits) == 2
        restore = message.edits[1]
        assert restore["content"] == "舊內容" and restore["embeds"] == [embed]
        assert [c.custom_id for c in restore["view"].children] == [f"ReactionRole_900_{ROLE_OK}"]
        assert client.bot.views[-1][1] is restore["view"]
        assert client.repo.messages[900]["buttons"][0]["role_id"] == ROLE_OK

    # --- content_locked ---

    def test_content_locked_allows_buttons_only(self, client):
        embeds = [discord.Embed(title="一"), discord.Embed(title="二")]
        message = seed(client, 900, [btn(ROLE_OK)], message=FakeMessage(900, "", embeds))
        r = put(client, 900, [btn(ROLE_OK), btn(ROLE_B, "新")], message=None)
        assert r.status_code == 200, r.text
        assert set(message.edits[0]) == {"view"}  # 只動按鈕，不碰內容與 embed
        assert message.embeds == embeds
        assert client.repo.messages[900]["content_json"] is None
        assert len(client.repo.messages[900]["buttons"]) == 2

    # --- 位階與失效 ---
    def test_locked_button_cannot_be_modified_but_can_be_deleted_or_kept(self, client):
        message = seed(client, 900, [btn(ROLE_HIGH, "幹部"), btn(ROLE_OK, "活動")], content=OLD)
        # 修改
        for changed in (btn(ROLE_HIGH, "改標題"), btn(ROLE_HIGH, "幹部", "🎉"), btn(ROLE_HIGH, "幹部", None, 3)):
            r = put(client, 900, [changed, btn(ROLE_OK, "活動")])
            assert r.status_code == 400 and r.json()["error"] == "locked_button", changed
            assert fields(r)[0][0] == "buttons.0.role_id"
        assert message.edits == []
        # 原樣保留（含調整順序）
        assert put(client, 900, [btn(ROLE_OK, "活動"), btn(ROLE_HIGH, "幹部")]).status_code == 200
        # 刪除
        assert put(client, 900, [btn(ROLE_OK, "活動")]).status_code == 200
        assert [b["role_id"] for b in client.repo.messages[900]["buttons"]] == [ROLE_OK]


# ====== repository（真實 PostgreSQL） ======
R_GUILD = 8_800_000_000_000_001
R_CHANNEL = 8_800_000_000_000_002
R_OTHER_GUILD = 8_800_000_000_000_003


def option(
    mid: int, rid: int, title: str = "t", position: int = 0, emoji: str | None = None, style: int | None = 1
) -> ReactionRoleOption:
    return ReactionRoleOption(
        message_id=mid, role_id=rid, title=title, description=None, emoji=emoji, style=style, position=position
    )


class TestRepository:
    def test_list_guild_orders_by_message_and_filters_guild(self, repo):
        for mid, guild in [
            (8_800_000_000_000_202, R_GUILD),
            (8_800_000_000_000_201, R_GUILD),
            (8_800_000_000_000_203, R_OTHER_GUILD),
        ]:
            repo.merge(ReactionRoleMessage(guild_id=guild, channel_id=R_CHANNEL, message_id=mid))
            repo.merge(option(mid, 1))
        assert [m.message_id for m, _ in repo.list_guild_reaction_roles(R_GUILD)] == [
            8_800_000_000_000_201,
            8_800_000_000_000_202,
        ]
        assert repo.list_guild_reaction_roles(8_800_000_000_999_999) == []

    def test_replace_only_touches_that_message(self, repo):
        a, b = 8_800_000_000_000_800, 8_800_000_000_000_801
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, a, "a", [option(a, 1)])
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, b, "b", [option(b, 1)])
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, a, "a2", [option(a, 2)])
        assert [x["role_id"] for x in repo.get_reaction_role_snapshot(b)["buttons"]] == [1]

    def test_replace_is_atomic(self, repo):
        mid = 8_800_000_000_000_900
        repo.replace_reaction_role_message(R_GUILD, R_CHANNEL, mid, "old", [option(mid, 1, "a"), option(mid, 2, "b")])
        with pytest.raises(Exception):  # noqa: B017  重複主鍵 (message_id, role_id) 使 commit 失敗
            repo.replace_reaction_role_message(
                R_GUILD, R_CHANNEL, mid, "new", [option(mid, 3, "x"), option(mid, 3, "y")]
            )
        snap = repo.get_reaction_role_snapshot(mid)
        assert snap["content_json"] == "old"
        assert [b["role_id"] for b in snap["buttons"]] == [1, 2]
