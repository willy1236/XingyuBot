"""starDiscord/ticket_lobby.py：大廳的建立、更新、移除（假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from starDiscord.ticket_lobby import LobbyConflict, LobbyError, LobbyValues, NewChannel, remove_lobby, save_lobby
from starlib.database import TicketChannelLobby
from starlib.message_content import EmbedContent, MessageContent, from_json
from tests.tickets.lobby_helpers import (
    CATEGORY_OWN,
    CATEGORY_TICKET,
    GUILD_ID,
    LOBBY_A,
    LOBBY_NEW,
    OLD_MESSAGE,
    ROLE_1,
    ROLE_2,
    T1,
    T2,
    FakeChannel,
    FakeMessage,
    add_ticket,
    env,  # noqa: F401  (fixture)
)


def values(**kw) -> LobbyValues:
    base = dict(
        channel=LOBBY_A,
        ticket_category_id=CATEGORY_TICKET,
        manager_role_ids=[ROLE_1],
        name_prefix="report",
        one_per_user=True,
        max_open=None,
        message=MessageContent(embed=EmbedContent(description="請按按鈕")),
        button_label="開單",
        button_emoji=None,
        reason="測試 透過後台：大廳",
    )
    base.update(kw)
    return LobbyValues(**base)


def run(coro):
    return asyncio.run(coro)


def add_old_lobby(env, **kw):
    """已存在的大廳與它的訊息"""
    msg = FakeMessage(OLD_MESSAGE)
    env.guild.lobby.messages[OLD_MESSAGE] = msg
    env.repo.merge(
        TicketChannelLobby(
            channel_id=LOBBY_A,
            category_id=1,
            guild_id=GUILD_ID,
            message_id=OLD_MESSAGE,
            ticket_category_id=CATEGORY_TICKET,
            name_prefix="old",
            **kw,
        )
    )
    env.repo.set_lobby_manager_roles(LOBBY_A, [ROLE_1])
    return msg


class TestCreate:
    def test_existing_channel_sends_message_with_view_and_saves(self, env):
        result = run(save_lobby(env.guild, values(button_emoji="🎫", manager_role_ids=[ROLE_2, ROLE_1])))

        [(message, kwargs)] = env.guild.lobby.sent
        assert kwargs["embeds"][0].description == "請按按鈕"
        assert kwargs["allowed_mentions"].everyone is False
        button = kwargs["view"].children[0]
        assert (button.label, str(button.emoji), button.custom_id) == ("開單", "🎫", f"create_ticket_{LOBBY_A}")
        assert env.bot.views[0][0] == message.id
        assert (result.channel_id, result.message_id, result.failures) == (LOBBY_A, message.id, [])

        snap = env.repo.get_ticket_lobby_snapshot(LOBBY_A)
        assert snap["message_id"] == message.id
        assert snap["manager_role_ids"] == sorted([ROLE_1, ROLE_2])
        assert (snap["name_prefix"], snap["button_label"], snap["button_emoji"], snap["category_id"]) == (
            "report",
            "開單",
            "🎫",
            CATEGORY_OWN,
        )
        assert from_json(snap["content_json"]).embed.description == "請按按鈕"  # pyright: ignore[reportOptionalMemberAccess]

    def test_db_failure_deletes_message_and_created_channel(self, env, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(env.repo, "insert_ticket_lobby", boom)
        with pytest.raises(LobbyError) as e:
            run(save_lobby(env.guild, values(channel=NewChannel("x", CATEGORY_TICKET))))
        assert e.value.code == "save_failed"
        created = env.guild.channels[LOBBY_NEW]
        assert created.sent[0][0].deleted
        assert created.deleted
        assert created.delete_reason == "測試 透過後台：大廳"


class TestUpdate:
    def original(self, **kw):
        return {
            "ticket_category_id": CATEGORY_TICKET,
            "name_prefix": "old",
            "one_per_user": True,
            "max_open": None,
            "content_json": None,
            "button_label": None,
            "button_emoji": None,
            **kw,
        }

    def test_conflict_restores_message_and_writes_nothing(self, env):
        old = add_old_lobby(env, max_open=5)
        with pytest.raises(LobbyConflict) as e:
            run(save_lobby(env.guild, values(previous_channel_id=LOBBY_A, original=self.original())))
        assert not e.value.deleted
        assert len(old.edits) == 2  # 先編輯，衝突後還原
        assert old.edits[1]["content"] == "舊"
        assert env.repo.get_ticket_lobby_snapshot(LOBBY_A)["name_prefix"] == "old"

    def test_channel_change_moves_tickets_and_keeps_number(self, env):
        add_old_lobby(env, next_number=6)
        add_ticket(env, T1)
        del env.guild.channels[LOBBY_A]  # 原大廳頻道被刪除
        new = FakeChannel(LOBBY_NEW)
        env.guild.channels[LOBBY_NEW] = new
        result = run(
            save_lobby(env.guild, values(channel=LOBBY_NEW, previous_channel_id=LOBBY_A, original=self.original()))
        )
        assert result.channel_id == LOBBY_NEW
        assert len(new.sent) == 1
        assert env.repo.get_ticket_lobby_snapshot(LOBBY_A) is None
        snap = env.repo.get_ticket_lobby_snapshot(LOBBY_NEW)
        assert (snap["next_number"], snap["message_id"]) == (6, new.sent[0][0].id)
        assert env.repo.get_ticket_channel(T1).lobby_channel_id == LOBBY_NEW

    def test_channel_change_refused_while_old_channel_exists(self, env):
        add_old_lobby(env)
        env.guild.channels[LOBBY_NEW] = FakeChannel(LOBBY_NEW)
        with pytest.raises(LobbyError) as e:
            run(save_lobby(env.guild, values(channel=LOBBY_NEW, previous_channel_id=LOBBY_A, original=self.original())))
        assert e.value.code == "channel_in_use"
        with pytest.raises(LobbyError) as e:
            run(
                save_lobby(
                    env.guild,
                    values(
                        channel=NewChannel("x", CATEGORY_TICKET), previous_channel_id=LOBBY_A, original=self.original()
                    ),
                )
            )
        assert e.value.code == "channel_in_use"
        assert env.guild.created == []

    def test_manager_role_changes_applied_to_tickets(self, env):
        add_old_lobby(env)
        add_ticket(env, T1)
        add_ticket(env, T2, closed=True, saved={f"role:{ROLE_1}": True})
        result = run(
            save_lobby(
                env.guild,
                values(previous_channel_id=LOBBY_A, original=self.original(), manager_role_ids=[ROLE_2]),
            )
        )
        assert result.failures == []
        open_calls = env.guild.channels[T1].permission_calls
        assert [(c[0], c[2]) for c in open_calls] == [(ROLE_2, "測試 透過後台：大廳"), (ROLE_1, "測試 透過後台：大廳")]
        assert open_calls[1][1] is None
        saved = json.loads(env.repo.get_ticket_channel(T2).locked_overwrites_json)
        assert saved == {f"role:{ROLE_2}": True}
        assert env.repo.get_ticket_lobby_snapshot(LOBBY_A)["manager_role_ids"] == [ROLE_2]


class TestRemove:
    def test_removes_button_marks_removed_and_unassigns(self, env):
        old = add_old_lobby(env)
        add_ticket(env, T1)
        run(remove_lobby(env.guild, LOBBY_A))
        assert old.edits == [{"view": None}]
        assert env.repo.get_ticket_lobby_snapshot(LOBBY_A)["removed_at"] is not None
        assert env.repo.get_ticket_channel(T1).lobby_channel_id is None
        assert env.repo.list_guild_ticket_lobbies(GUILD_ID) == []


class TestConcurrency:
    """同一個大廳的修改與移除互相序列化（每大廳一把鎖）"""

    def original(self):
        return TestUpdate().original()

    def test_two_updates_loser_restores_winners_content(self, env):
        msg = add_old_lobby(env)

        async def both():
            a = asyncio.create_task(
                save_lobby(
                    env.guild,
                    values(
                        previous_channel_id=LOBBY_A,
                        original=self.original(),
                        name_prefix="a",
                        message=MessageContent(content="A 的內容"),
                    ),
                )
            )
            b = asyncio.create_task(
                save_lobby(
                    env.guild,
                    values(
                        previous_channel_id=LOBBY_A,
                        original=self.original(),
                        name_prefix="b",
                        message=MessageContent(content="B 的內容"),
                    ),
                )
            )
            return await asyncio.gather(a, b, return_exceptions=True)

        a, b = run(both())
        assert not isinstance(a, BaseException)
        assert isinstance(b, LobbyConflict)
        assert env.repo.get_ticket_lobby_snapshot(LOBBY_A)["name_prefix"] == "a"
        # 敗方的還原用的是勝方存檔後的內容，不會蓋回舊內容
        assert msg.content == "A 的內容"
        assert msg.view is not None

    def test_remove_then_update_does_not_bring_the_button_back(self, env):
        msg = add_old_lobby(env)

        async def both():
            removing = asyncio.create_task(remove_lobby(env.guild, LOBBY_A))
            updating = asyncio.create_task(
                save_lobby(env.guild, values(previous_channel_id=LOBBY_A, original=self.original()))
            )
            return await asyncio.gather(removing, updating, return_exceptions=True)

        removed, updated = run(both())
        assert removed is True
        assert isinstance(updated, LobbyConflict)
        assert updated.deleted
        assert msg.view is None
        assert msg.edits == [{"view": None}]

    def test_two_creates_on_one_channel_only_one_wins(self, env):
        async def both():
            return await asyncio.gather(
                save_lobby(env.guild, values()), save_lobby(env.guild, values()), return_exceptions=True
            )

        first, second = run(both())
        assert not isinstance(first, BaseException)
        assert isinstance(second, LobbyError) and second.code == "lobby_exists"
        assert len(env.guild.lobby.sent) == 1
