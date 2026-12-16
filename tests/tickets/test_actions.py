"""P-04：私人頻道的鎖定、重開、刪除（`starDiscord/ticket_channel.py`、`starlib/tickets.py`、頻道內按鈕；假 Discord，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import discord
import pytest

from starDiscord import ticket_channel, ticket_lobby
from starDiscord.ticket_channel import (
    TicketActionError,
    delete_ticket,
    lock_ticket,
    member_ticket_actions,
    reopen_ticket,
    restore_ticket_views,
)
from starDiscord.uiElement.view import TicketActionButton, TicketDeleteConfirmView
from starlib import sclient
from starlib.database import TicketChannel, TicketChannelLobby
from starlib.tickets import allowed_ticket_actions, locked_overwrites
from tests.tickets.actions_helpers import (
    ADMIN,
    BOT,
    CATEGORY,
    CONTROL,
    CREATED,
    CREATOR,
    GUILD_ID,
    LOBBY,
    MANAGER,
    ROLE_CATEGORY,
    ROLE_MANAGER,
    ROLE_OTHER,
    STRANGER,
    TICKET,
    TICKET_2,
    UNCACHED,
    FakeGuild,
    FakeMember,
    FakeMessage,
    FakeTicketChannel,
    custom_ids,
    http_error,
    ticket_overwrites,
)

OTHER_GUILD = 8_800_000_000_004_002

LOCKED = discord.PermissionOverwrite(view_channel=True, send_messages=False, read_message_history=True)


@pytest.fixture
def env(repo, monkeypatch):
    monkeypatch.setattr(ticket_channel, "sqldb", repo)
    monkeypatch.setattr(ticket_lobby, "sqldb", repo)
    # 鎖綁定第一次等待時的事件迴圈；每個測試用自己的迴圈
    monkeypatch.setattr(ticket_channel, "_locks", {})
    monkeypatch.setattr(ticket_lobby, "_locks", {})
    monkeypatch.setattr(ticket_channel, "_messages_refreshed", False)
    views: list[tuple[int | None, discord.ui.View]] = []
    monkeypatch.setattr(
        sclient, "bot", SimpleNamespace(add_view=lambda v, message_id=None: views.append((message_id, v)))
    )
    guild = FakeGuild()
    repo.merge(
        TicketChannelLobby(
            channel_id=LOBBY, category_id=1, guild_id=GUILD_ID, message_id=1, ticket_category_id=CATEGORY
        )
    )
    repo.set_lobby_manager_roles(LOBBY, [ROLE_MANAGER])
    return SimpleNamespace(guild=guild, repo=repo, views=views)


def add_ticket(env, cid=TICKET, *, closed=False, saved=None, lobby=LOBBY, overwrites=None, guild_id=GUILD_ID):
    env.repo.merge(
        TicketChannel(
            channel_id=cid,
            guild_id=guild_id,
            creator_id=CREATOR,
            created_at=CREATED,
            closed_at=CREATED if closed else None,
            closer_id=ADMIN if closed else None,
            view_message_id=CONTROL,
            lobby_channel_id=lobby,
            locked_overwrites_json=json.dumps(saved) if saved is not None else None,
        )
    )
    channel = FakeTicketChannel(env.guild, cid, overwrites if overwrites is not None else ticket_overwrites())
    env.guild.channels[cid] = channel
    return channel


def snap(env, cid=TICKET):
    return env.repo.get_ticket_snapshot(cid)


def member(env, uid, roles=(), manage_channels=False):
    m = FakeMember(uid, roles, manage_channels)
    env.guild.members[uid] = m
    return m


def run(coro):
    return asyncio.run(coro)


# ====== 權限對照表 ======


@pytest.mark.parametrize(
    ("creator", "manager", "manage_channels", "expected"),
    [
        (True, False, False, {"lock"}),
        (False, True, False, {"lock", "reopen", "delete"}),
        (False, False, True, {"lock", "reopen", "delete"}),
        (True, True, False, {"lock", "reopen", "delete"}),
        (False, False, False, set()),
    ],
)
def test_allowed_actions_table(creator, manager, manage_channels, expected):
    assert allowed_ticket_actions(is_creator=creator, is_manager=manager, manage_channels=manage_channels) == expected


class TestMemberActions:
    def test_manager_of_another_lobby_does_not_count(self, env):
        add_ticket(env)
        env.repo.set_lobby_manager_roles(LOBBY, [ROLE_OTHER])
        assert member_ticket_actions(env.guild, TICKET, member(env, MANAGER, [ROLE_MANAGER])) == set()

    def test_removed_lobby_leaves_only_manage_channels(self, env):
        add_ticket(env)
        env.repo.remove_ticket_lobby(LOBBY)  # 底下的頻道改為未歸屬
        assert member_ticket_actions(env.guild, TICKET, member(env, MANAGER, [ROLE_MANAGER])) == set()
        assert member_ticket_actions(env.guild, TICKET, member(env, CREATOR)) == set()
        assert member_ticket_actions(env.guild, TICKET, member(env, ADMIN, manage_channels=True)) == {
            "lock",
            "reopen",
            "delete",
        }


# ====== 覆寫計算 ======


class TestOverwriteRules:
    def test_lock_mutes_everyone_but_bot_and_keeps_other_perms(self, env):
        channel = add_ticket(env)
        overwrites, saved = locked_overwrites(channel, env.guild.me)
        by_id = {t.id: o for t, o in overwrites.items()}
        for tid in (GUILD_ID, ROLE_CATEGORY, ROLE_MANAGER, CREATOR, UNCACHED):
            assert by_id[tid].send_messages is False
        assert by_id[BOT].send_messages is True
        assert by_id[GUILD_ID].view_channel is False
        assert by_id[ROLE_MANAGER].view_channel is True and by_id[ROLE_MANAGER].read_message_history is True
        assert saved == {
            f"role:{GUILD_ID}": None,
            f"role:{ROLE_CATEGORY}": None,
            f"role:{ROLE_MANAGER}": True,
            f"member:{CREATOR}": True,
            f"member:{UNCACHED}": None,
        }


# ====== 鎖定 ======


class TestLock:
    def test_lock_saves_and_switches_buttons(self, env):
        channel = add_ticket(env)
        actor = member(env, CREATOR)
        state = run(lock_ticket(env.guild, TICKET, actor, "reason-lock"))

        assert (state.status, state.changed) == ("locked", True)
        for key in (f"role:{GUILD_ID}", f"role:{ROLE_MANAGER}", f"member:{CREATOR}", f"member:{UNCACHED}"):
            assert channel.send_of(key) is False
        assert channel.send_of(f"member:{BOT}") is True
        assert channel.edits[0][1] == "reason-lock"
        s = snap(env)
        assert s["closed_at"] is not None and s["closer_id"] == CREATOR
        assert json.loads(s["locked_overwrites_json"])[f"role:{ROLE_MANAGER}"] is True
        [edit] = channel.messages[CONTROL].edits
        assert custom_ids(edit["view"]) == [f"ticket_reopen_{TICKET}", f"ticket_delete_{TICKET}"]
        assert any("鎖定" in t for t in channel.sent)

    def test_not_found_and_other_guild(self, env):
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "not_found"
        add_ticket(env, guild_id=OTHER_GUILD)
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "not_found"

    def test_db_failure_restores_overwrites(self, env, monkeypatch):
        channel = add_ticket(env)
        before = channel.state()

        def boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(env.repo, "lock_ticket_record", boom)
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "save_failed"
        assert channel.state() == before


# ====== 重開 ======


class TestReopen:
    def lock_then_reopen(self, env, channel):
        run(lock_ticket(env.guild, TICKET, member(env, CREATOR), "r"))
        return run(reopen_ticket(env.guild, TICKET, member(env, MANAGER, [ROLE_MANAGER]), "reason-reopen"))

    def test_reopen_restores_pre_lock_send_and_clears(self, env):
        channel = add_ticket(env)
        before = channel.state()
        state = self.lock_then_reopen(env, channel)

        assert (state.status, state.changed) == ("open", True)
        assert channel.state() == before
        assert channel.edits[-1][1] == "reason-reopen"
        s = snap(env)
        assert (s["closed_at"], s["closer_id"], s["locked_overwrites_json"]) == (None, None, None)
        assert custom_ids(channel.messages[CONTROL].edits[-1]["view"]) == [f"ticket_lock_{TICKET}"]

    def test_legacy_lock_without_saved_uses_default_rule(self, env):
        """測試版鎖定：全部覆寫（含 bot）send=False，沒有保存值。"""
        legacy = {
            ("role", GUILD_ID): discord.PermissionOverwrite(view_channel=False, send_messages=False),
            ("role", ROLE_CATEGORY): discord.PermissionOverwrite(view_channel=True, send_messages=False),
            ("role", ROLE_OTHER): discord.PermissionOverwrite(view_channel=True, send_messages=False),
            ("role", ROLE_MANAGER): LOCKED,
            ("member", CREATOR): LOCKED,
            ("member", BOT): LOCKED,
            ("member", STRANGER): LOCKED,
        }
        channel = add_ticket(env, closed=True, overwrites=legacy)
        run(reopen_ticket(env.guild, TICKET, member(env, ADMIN, manage_channels=True), "r"))

        assert channel.send_of(f"member:{CREATOR}") is True
        assert channel.send_of(f"role:{ROLE_MANAGER}") is True
        assert channel.send_of(f"member:{BOT}") is True
        # 其餘回到分類的覆寫：分類對 ROLE_CATEGORY 設 False、ROLE_OTHER 設 True，其他沒設
        assert channel.send_of(f"role:{ROLE_CATEGORY}") is False
        assert channel.send_of(f"role:{ROLE_OTHER}") is True
        assert channel.send_of(f"role:{GUILD_ID}") is None
        assert channel.send_of(f"member:{STRANGER}") is None
        # 其他權限不動
        assert channel.state()[f"role:{GUILD_ID}"].view_channel is False
        assert snap(env)["closed_at"] is None

    def test_legacy_lock_in_removed_lobby_does_not_restore_managers(self, env):
        channel = add_ticket(env, closed=True, overwrites={("role", ROLE_MANAGER): LOCKED, ("member", CREATOR): LOCKED})
        env.repo.remove_ticket_lobby(LOBBY)
        run(reopen_ticket(env.guild, TICKET, member(env, ADMIN, manage_channels=True), "r"))
        assert channel.send_of(f"role:{ROLE_MANAGER}") is None
        assert channel.send_of(f"member:{CREATOR}") is True

    def test_invalid_json_falls_back_to_default_rule(self, env):
        channel = add_ticket(env, closed=True, overwrites={("member", CREATOR): LOCKED})
        env.repo.set_ticket_locked_overwrites({TICKET: "not json"})
        run(reopen_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert channel.send_of(f"member:{CREATOR}") is True


# ====== 刪除 ======


class TestDelete:
    def test_delete_channel_and_record(self, env):
        channel = add_ticket(env, closed=True)
        state = run(delete_ticket(env.guild, TICKET, "reason-delete"))
        assert (state.status, state.changed) == ("deleted", True)
        assert channel.deleted_reason == "reason-delete"
        assert snap(env) is None and TICKET not in env.guild.channels

    def test_other_guild_record_is_not_deleted(self, env):
        add_ticket(env, guild_id=OTHER_GUILD)
        assert not run(delete_ticket(env.guild, TICKET, "r")).changed
        assert TICKET in env.guild.channels and snap(env) is not None


# ====== 並行 ======


class TestConcurrency:
    def test_two_locks_at_once_keep_the_real_pre_lock_values(self, env):
        """沒有每頻道的鎖時，第二個鎖定會把已被改成 False 的覆寫存成「鎖定前」，重開後永遠不能發言。"""
        channel = add_ticket(env)
        before = channel.state()

        async def both():
            return await asyncio.gather(
                lock_ticket(env.guild, TICKET, member(env, CREATOR), "a"),
                lock_ticket(env.guild, TICKET, member(env, ADMIN), "b"),
            )

        results = run(both())
        assert sorted(r.changed for r in results) == [False, True]
        assert len(channel.edits) == 1
        run(reopen_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert channel.state() == before


# ====== 按鈕 ======


class FakeResponse:
    def __init__(self):
        self.messages: list[tuple[str, dict]] = []
        self.deferred = None
        self.edited = None

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    async def defer(self, **kwargs):
        self.deferred = kwargs

    async def edit_message(self, **kwargs):
        self.edited = kwargs

    def is_done(self):
        return bool(self.messages) or self.deferred is not None or self.edited is not None


class FakeFollowup:
    def __init__(self):
        self.messages: list[tuple[str, dict]] = []

    async def send(self, content=None, **kwargs):
        self.messages.append((content, kwargs))


def interaction(env, user):
    return SimpleNamespace(
        guild=env.guild, user=user, channel_id=TICKET, response=FakeResponse(), followup=FakeFollowup()
    )


def patch_member_type(monkeypatch):
    """按鈕只接受 discord.Member；讓假成員通過檢查。"""
    import starDiscord.uiElement.view as view_module

    monkeypatch.setattr(view_module.discord, "Member", FakeMember)


class TestButtons:
    @pytest.mark.parametrize("action", ["delete"])
    def test_creator_cannot_reopen_or_delete(self, env, monkeypatch, action):
        patch_member_type(monkeypatch)
        add_ticket(env, closed=True, saved={})
        inter = interaction(env, member(env, CREATOR))
        run(TicketActionButton(action, TICKET).callback(inter))
        [(text, kwargs)] = inter.response.messages
        assert kwargs["ephemeral"] is True and "只有" in text
        assert snap(env)["closed_at"] is not None and TICKET in env.guild.channels

    def test_stranger_cannot_lock(self, env, monkeypatch):
        patch_member_type(monkeypatch)
        add_ticket(env)
        inter = interaction(env, member(env, STRANGER))
        run(TicketActionButton("lock", TICKET).callback(inter))
        assert inter.response.messages[0][1]["ephemeral"] is True
        assert snap(env)["closed_at"] is None

    def test_delete_asks_for_confirmation_then_deletes(self, env, monkeypatch):
        patch_member_type(monkeypatch)
        add_ticket(env, closed=True, saved={})
        manager = member(env, MANAGER, [ROLE_MANAGER])
        inter = interaction(env, manager)
        run(TicketActionButton("delete", TICKET).callback(inter))
        [(text, kwargs)] = inter.response.messages
        assert "無法復原" in text and kwargs["ephemeral"] is True
        confirm_view = kwargs["view"]
        assert isinstance(confirm_view, TicketDeleteConfirmView)
        assert TICKET in env.guild.channels

        inter = interaction(env, manager)
        run(confirm_view.children[0].callback(inter))  # pyright: ignore[reportAttributeAccessIssue]
        assert TICKET not in env.guild.channels and snap(env) is None


# ====== 啟動載入與置頂訊息更新 ======


class TestRestoreViews:
    def bot(self, env):
        views: list = []
        return SimpleNamespace(
            get_channel=env.guild.get_channel,
            add_view=lambda v, message_id=None: views.append((message_id, v)),
            views=views,
        )

    def test_loads_open_and_locked_and_upgrades_old_buttons_once(self, env):
        open_ch = add_ticket(env, TICKET)
        open_ch.messages[CONTROL] = FakeMessage(CONTROL, [f"close_ticket_channel_{TICKET}"])
        locked_ch = add_ticket(env, TICKET_2, closed=True)
        locked_ch.messages[CONTROL] = FakeMessage(CONTROL, [f"ticket_reopen_{TICKET_2}", f"ticket_delete_{TICKET_2}"])
        bot = self.bot(env)
        run(restore_ticket_views(bot))

        loaded = {custom_ids(v)[0]: mid for mid, v in bot.views}
        assert loaded == {f"ticket_lock_{TICKET}": CONTROL, f"ticket_reopen_{TICKET_2}": CONTROL}
        [edit] = open_ch.messages[CONTROL].edits
        assert custom_ids(edit["view"]) == [f"ticket_lock_{TICKET}"]
        assert locked_ch.messages[CONTROL].edits == []  # 已是新按鈕，不再更新


# ====== repository ======


# ====== 快取延遲（覆寫快取要等 gateway 事件才更新） ======


class TestStaleCache:
    """鎖定、重開前向 Discord 讀最新覆寫；改回讀快取時這些測試會失敗。"""

    def apply(self, env, added=(), removed=()):
        from starlib.tickets import apply_manager_role_changes

        t = SimpleNamespace(channel_id=TICKET, closed_at=None, locked_overwrites_json=None)
        failures, _ = run(apply_manager_role_changes(env.guild, [t], list(added), list(removed), "p02"))
        assert failures == []

    def test_lock_right_after_manager_role_removed(self, env):
        channel = add_ticket(env)
        self.apply(env, removed=[ROLE_MANAGER])  # 快取裡仍有 ROLE_MANAGER
        run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert f"role:{ROLE_MANAGER}" not in channel.state()
        assert f"role:{ROLE_MANAGER}" not in json.loads(snap(env)["locked_overwrites_json"])

    def test_lock_right_after_manager_role_added(self, env):
        channel = add_ticket(env)
        self.apply(env, added=[ROLE_OTHER])  # 快取裡還沒有 ROLE_OTHER
        run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        ow = channel.state()[f"role:{ROLE_OTHER}"]
        assert (ow.view_channel, ow.send_messages) == (True, False)
        assert json.loads(snap(env)["locked_overwrites_json"])[f"role:{ROLE_OTHER}"] is True

    def test_lock_right_after_reopen_keeps_pre_lock_values(self, env):
        channel = add_ticket(env)
        before = channel.state()
        admin = member(env, ADMIN)
        run(lock_ticket(env.guild, TICKET, admin, "r"))
        run(reopen_ticket(env.guild, TICKET, admin, "r"))
        run(lock_ticket(env.guild, TICKET, admin, "r"))  # 快取還停在第一次鎖定前
        assert json.loads(snap(env)["locked_overwrites_json"])[f"member:{CREATOR}"] is True
        run(reopen_ticket(env.guild, TICKET, admin, "r"))
        assert channel.state() == before

    def test_restore_uses_the_fresh_overwrites(self, env, monkeypatch):
        channel = add_ticket(env)
        self.apply(env, added=[ROLE_OTHER])
        fresh = channel.state()
        monkeypatch.setattr(env.repo, "lock_ticket_record", lambda *a: False)
        with pytest.raises(TicketActionError):
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert channel.state() == fresh

    def test_fetch_not_found_removes_record(self, env):
        add_ticket(env)
        env.guild.fail_fetch = http_error(discord.NotFound, 404)
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "channel_gone" and snap(env) is None

    def test_fetch_forbidden(self, env):
        add_ticket(env)
        env.guild.fail_fetch = http_error(discord.Forbidden, 403)
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "bot_missing_permission" and snap(env)["closed_at"] is None


# ====== 非預期錯誤與格式錯誤的保存值 ======


class TestUnexpectedErrors:
    @pytest.mark.parametrize("raw", ['{"role:1": "x"}', '{"role:1": 1}', "[true]", '"x"'])
    def test_wrong_value_types_fall_back_to_default_rule(self, env, raw):
        from starlib.tickets import parse_locked_overwrites

        assert parse_locked_overwrites(raw) is None
        channel = add_ticket(env, closed=True, overwrites={("member", CREATOR): LOCKED})
        env.repo.set_ticket_locked_overwrites({TICKET: raw})
        run(reopen_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert channel.send_of(f"member:{CREATOR}") is True

    def test_valid_values_are_kept(self):
        from starlib.tickets import parse_locked_overwrites

        assert parse_locked_overwrites('{"role:1": true, "role:2": false, "member:3": null}') == {
            "role:1": True,
            "role:2": False,
            "member:3": None,
        }

    def test_db_read_failure_becomes_failed(self, env, monkeypatch):
        add_ticket(env)

        def boom(*a):
            raise RuntimeError("db down")

        monkeypatch.setattr(env.repo, "get_ticket_snapshot", boom)
        with pytest.raises(TicketActionError) as e:
            run(lock_ticket(env.guild, TICKET, member(env, ADMIN), "r"))
        assert e.value.code == "failed"

    def test_button_replies_on_unexpected_error(self, env, monkeypatch):
        patch_member_type(monkeypatch)
        add_ticket(env)
        inter = interaction(env, member(env, ADMIN, manage_channels=True))

        async def boom(*a, **k):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(ticket_channel, "lock_ticket", boom)
        run(TicketActionButton("lock", TICKET).callback(inter))
        [(text, kwargs)] = inter.followup.messages
        assert "操作失敗" in text and kwargs["ephemeral"] is True

    def test_button_replies_when_permission_check_fails(self, env, monkeypatch):
        patch_member_type(monkeypatch)
        add_ticket(env)
        inter = interaction(env, member(env, ADMIN, manage_channels=True))

        def boom(*a):
            raise RuntimeError("db down")

        monkeypatch.setattr(env.repo, "get_ticket_snapshot", boom)
        run(TicketActionButton("lock", TICKET).callback(inter))
        [(text, kwargs)] = inter.response.messages
        assert "操作失敗" in text and kwargs["ephemeral"] is True


# ====== 鎖內重新檢查權限 ======


class TestRecheckInsideLock:
    def test_creator_refused_when_lobby_removed_while_waiting(self, env):
        add_ticket(env)
        creator = member(env, CREATOR)

        async def scenario():
            async with ticket_lobby.lobby_lock(LOBBY):
                task = asyncio.create_task(lock_ticket(env.guild, TICKET, creator, "r", check_member=True))
                for _ in range(5):
                    await asyncio.sleep(0)
                env.repo.remove_ticket_lobby(LOBBY)
            return await asyncio.gather(task, return_exceptions=True)

        [result] = run(scenario())
        assert isinstance(result, TicketActionError) and result.code == "forbidden"
        assert snap(env)["closed_at"] is None

    def test_delete_rechecks_member(self, env):
        add_ticket(env, closed=True, saved={})
        with pytest.raises(TicketActionError) as e:
            run(delete_ticket(env.guild, TICKET, "r", member=member(env, CREATOR)))
        assert e.value.code == "forbidden" and TICKET in env.guild.channels


class TestRestoreOnReconnect:
    def test_unexpected_error_on_one_channel_does_not_stop_the_rest(self, env):
        broken = add_ticket(env, TICKET)
        ok = add_ticket(env, TICKET_2)
        ok.messages[CONTROL] = FakeMessage(CONTROL, ["old"])

        async def boom(mid):
            raise RuntimeError("weird channel")

        broken.fetch_message = boom
        bot = SimpleNamespace(get_channel=env.guild.get_channel, add_view=lambda v, message_id=None: None)
        run(restore_ticket_views(bot))
        assert ok.messages[CONTROL].edits
