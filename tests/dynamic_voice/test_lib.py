"""動態語音 S-01：bot 權限檢查、模板規則，以及大廳寫入與 cache 同步。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import update

from starlib.database.postgresql.models import DynamicVoiceLobby

GUILD_ID = 1001
OTHER_GUILD_ID = 1002


def perms(**missing: bool) -> SimpleNamespace:
    values = dict(manage_channels=True, manage_roles=True, move_members=True, send_messages=True, view_channel=True)
    values.update({k: False for k in missing})
    return SimpleNamespace(**values)


def lobby_channel(*, category_missing=(), channel_missing=(), guild_missing=(), has_category=True) -> SimpleNamespace:
    category = (
        SimpleNamespace(permissions_for=lambda _me: perms(**dict.fromkeys(category_missing, True)))
        if has_category
        else None
    )
    me = SimpleNamespace(guild_permissions=perms(**dict.fromkeys(guild_missing, True)))
    return SimpleNamespace(
        guild=SimpleNamespace(me=me),
        category=category,
        permissions_for=lambda _me: perms(**dict.fromkeys(channel_missing, True)),
    )


class TestLobbyRepository:
    @pytest.fixture(autouse=True)
    def _cache(self, repo):
        repo.cache.dynamic_voice_lobby.load({})
        repo.cache.dynamic_voice_room.load([])

    def keys(self, repo):
        return set(repo.cache.dynamic_voice_lobby.raw())

    def test_other_guild_lobby_untouched(self, repo):
        repo.add_dynamic_voice_lobby(OTHER_GUILD_ID, 9)
        repo.add_dynamic_voice_lobby(GUILD_ID, 1)
        repo.add_dynamic_voice_lobby(GUILD_ID, 2)
        assert self.keys(repo) == {2, 9}

    def test_remove_uses_fresh_value_when_session_is_stale(self, repo):
        repo.add_dynamic_voice_lobby(GUILD_ID, 1)
        # bot thread 的 session 留著 A：載入後，另一個 thread 把它換成 B（Core 更新不會刷新 identity map）
        stale = repo.get_dynamic_voice_lobby(GUILD_ID)  # identity map 是弱參照，要留著
        assert stale.channel_id == 1
        repo.session.connection().execute(
            update(DynamicVoiceLobby.__table__)
            .where(DynamicVoiceLobby.__table__.c.guild_id == GUILD_ID)
            .values(channel_id=2)
        )
        repo.cache.dynamic_voice_lobby.delete(1)
        repo.cache.dynamic_voice_lobby.set(
            2, DynamicVoiceLobby(guild_id=GUILD_ID, channel_id=2, default_room_name=None)
        )
        assert repo.get_dynamic_voice_lobby(GUILD_ID).channel_id == 1  # session 裡仍是舊值
        assert stale.channel_id == 1
        repo.remove_dynamic_voice_lobby(GUILD_ID)
        assert self.keys(repo) == set()

    def test_update_if_mismatch_returns_zero_and_keeps_cache(self, repo):
        repo.add_dynamic_voice_lobby(GUILD_ID, 1, "a")
        assert (
            repo.update_dynamic_voice_lobby_if(GUILD_ID, {"channel_id": 9, "default_room_name": "a"}, {"channel_id": 2})
            == 0
        )
        assert self.keys(repo) == {1}
        assert repo.cache.dynamic_voice_lobby.get(1).default_room_name == "a"
