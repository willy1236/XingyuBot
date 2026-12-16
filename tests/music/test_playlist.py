"""個人歌單：repository（真實 PostgreSQL，交易結束後 rollback）與 music cog 輔助函式。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, select

from starDiscord.cmds import music as music_cog
from starDiscord.music_player import Song, guild_playing
from starlib import music_playlist as mp
from starlib import sqldb
from starlib.database import MusicPlaylist
from starlib.database.postgresql.client import SQLRepository
from starlib.exceptions import MusicCommandError, MusicPlaylistConflict
from starlib.identity import BotIdentity

# ─── Repository ─────────────────────────────────────────────────────────────


@pytest.fixture
def repo():
    """綁在外層交易上的 repository，repository 內的 commit 只會提交 savepoint，測試結束整個 rollback。"""
    connection = sqldb.engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    repository = SQLRepository(sqldb.engine, session)
    try:
        yield repository
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def user_id() -> UUID:
    return uuid4()


def _rows(n: int, prefix: str = "song") -> list[tuple[str, str, int | None]]:
    return [(f"https://example.com/{prefix}{i}", f"{prefix}{i}", 60 + i) for i in range(n)]


class TestMusicPlaylistRepository:
    def test_delete_playlist_removes_songs(self, repo, user_id):
        playlist = repo.create_music_playlist(user_id, "A")
        repo.add_music_playlist_songs(playlist.id, _rows(2))

        repo.delete_music_playlist(playlist.id)

        assert repo.get_music_playlists(user_id) == []
        assert repo.get_music_playlist_songs(playlist.id) == []


def _source(repo, playlist_id: int, url: str = "https://example.com/list", title: str | None = None):
    return repo.import_music_playlist_source(playlist_id, url, title, [])


def _replace(repo, source, rows, title: str | None = None) -> tuple[int, int]:
    [(added, removed, _dropped)] = repo.sync_music_playlist_sources(source.playlist_id, [(source, rows, title)], 500)
    return added, removed


class TestMusicPlaylistSource:
    @pytest.fixture
    def playlist(self, repo, user_id):
        return repo.create_music_playlist(user_id, "A")

    def _titles(self, repo, playlist):
        songs = repo.get_music_playlist_songs(playlist.id)
        assert [s.position for s in songs] == list(range(len(songs)))
        return [s.title for s in songs]

    def test_replace_keeps_manual_songs_in_place(self, repo, playlist):
        repo.add_music_playlist_songs(playlist.id, _rows(1, "manual_a"))
        source = _source(repo, playlist.id, "https://example.com/list", "外部")
        repo.add_music_playlist_songs(playlist.id, _rows(3, "src"), source_id=source.id)
        repo.add_music_playlist_songs(playlist.id, _rows(1, "manual_b"))

        # 外部歌單刪掉 src0、加入 new0
        added, removed = _replace(repo, source, [*_rows(3, "src")[1:], *_rows(1, "new")], "外部改名")

        assert (added, removed) == (1, 1)
        assert self._titles(repo, playlist) == ["manual_a0", "src1", "src2", "new0", "manual_b0"]
        assert repo.get_music_playlist_source(playlist.id, "https://example.com/list").title == "外部改名"

    def test_replace_only_touches_own_source(self, repo, playlist):
        a = _source(repo, playlist.id, "https://example.com/a", None)
        b = _source(repo, playlist.id, "https://example.com/b", None)
        repo.add_music_playlist_songs(playlist.id, _rows(2, "a"), source_id=a.id)
        repo.add_music_playlist_songs(playlist.id, _rows(2, "b"), source_id=b.id)

        _replace(repo, a, [])

        assert self._titles(repo, playlist) == ["b0", "b1"]
        assert [s.url for s in repo.get_music_playlist_sources(playlist.id)] == [
            "https://example.com/a",
            "https://example.com/b",
        ]

    def test_replace_matches_duplicate_urls_one_to_one(self, repo, playlist):
        source = _source(repo, playlist.id, "https://example.com/list", None)
        dup = ("https://example.com/dup", "dup", 60)
        repo.add_music_playlist_songs(playlist.id, [dup, dup], source_id=source.id)

        added, removed = _replace(repo, source, [dup, dup, dup])
        assert (added, removed) == (1, 0)

        added, removed = _replace(repo, source, [dup])
        assert (added, removed) == (0, 2)
        assert self._titles(repo, playlist) == ["dup"]


def _version(repo, playlist_id: int) -> int:
    repo.session.expire_all()
    return repo.session.exec(select(MusicPlaylist.version).where(MusicPlaylist.id == playlist_id)).one()


class TestMusicPlaylistVersion:
    @pytest.fixture
    def playlist(self, repo, user_id):
        return repo.create_music_playlist(user_id, "A")

    def test_every_write_bumps_once(self, repo, playlist):
        pid = playlist.id
        repo.add_music_playlist_songs(pid, _rows(3))
        assert _version(repo, pid) == 1
        source = _source(repo, pid, "https://example.com/list", None)
        assert _version(repo, pid) == 2
        repo.add_music_playlist_songs(pid, _rows(1, "src"), source_id=source.id)
        assert _version(repo, pid) == 3
        _replace(repo, source, _rows(2, "src"))
        assert _version(repo, pid) == 4
        repo.remove_music_playlist_song(pid, 0)
        assert _version(repo, pid) == 5
        repo.rename_music_playlist(pid, "B")
        assert _version(repo, pid) == 6
        ids = [s.id for s in repo.get_music_playlist_songs(pid)]
        repo.reorder_music_playlist_songs(pid, ids[::-1])
        assert _version(repo, pid) == 7
        repo.remove_music_playlist_songs(pid, ids[:1])
        assert _version(repo, pid) == 8

    def test_matching_version_writes_and_stale_version_is_rejected(self, repo, playlist):
        repo.add_music_playlist_songs(playlist.id, _rows(1), expected_version=0)
        assert _version(repo, playlist.id) == 1

        with pytest.raises(MusicPlaylistConflict) as exc:
            repo.add_music_playlist_songs(playlist.id, _rows(1, "late"), expected_version=0)
        assert exc.value.deleted is False
        assert repo.count_music_playlist_songs(playlist.id) == 1
        assert _version(repo, playlist.id) == 1

    @pytest.mark.parametrize(
        "write",
        [
            lambda repo, pid: repo.rename_music_playlist(pid, "B", expected_version=9),
            lambda repo, pid: repo.delete_music_playlist(pid, expected_version=9),
        ],
    )
    def test_every_checked_write_rejects_stale_version(self, repo, playlist, write):
        repo.add_music_playlist_songs(playlist.id, _rows(2))

        with pytest.raises(MusicPlaylistConflict):
            write(repo, playlist.id)
        assert repo.count_music_playlist_songs(playlist.id) == 2
        assert repo.get_music_playlist_sources(playlist.id) == []


class TestMusicPlaylistEditing:
    @pytest.fixture
    def playlist(self, repo, user_id):
        playlist = repo.create_music_playlist(user_id, "A")
        repo.add_music_playlist_songs(playlist.id, _rows(4))
        return playlist

    @pytest.mark.parametrize("pick", [lambda ids: ids[:-1]])
    def test_reorder_requires_exact_song_set(self, repo, playlist, pick):
        ids = [s.id for s in repo.get_music_playlist_songs(playlist.id)]

        with pytest.raises(ValueError):
            repo.reorder_music_playlist_songs(playlist.id, pick(ids))


class TestLocking:
    """並行寫入：用獨立連線（真的 commit），測試結束刪掉建立過的歌單。"""

    @pytest.fixture
    def real(self, monkeypatch):
        repos: list[SQLRepository] = []
        users: list[UUID] = []

        def make() -> SQLRepository:
            repository = SQLRepository(sqldb.engine, Session(sqldb.engine))
            repos.append(repository)
            return repository

        yield make, users
        # 先關掉測試用的連線（放掉可能殘留的鎖），再用新連線清資料，失敗的測試才不會卡住
        for repository in repos:
            repository.session.close()
        cleaner = SQLRepository(sqldb.engine, Session(sqldb.engine))
        for uid in users:
            for p in cleaner.get_music_playlists(uid):
                cleaner.delete_music_playlist(p.id)
        cleaner.session.close()

    @staticmethod
    def _run(fn):
        """在另一條 thread 跑 fn；回傳 (thread, done event, 結果或例外的 list)。"""
        done, outcome = threading.Event(), []

        def target():
            try:
                outcome.append(fn())
            except BaseException as e:  # noqa: BLE001
                outcome.append(e)
            finally:
                done.set()

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, done, outcome

    def test_command_write_waits_for_locked_playlist(self, real):
        make, users = real
        holder, writer = make(), make()
        uid = uuid4()
        users.append(uid)
        pid = holder.create_music_playlist(uid, "A").id

        with holder.lock_music_playlist(pid):
            thread, done, outcome = self._run(
                lambda: writer.add_music_playlist_songs(pid, _rows(1))
            )  # 不帶版本，如同指令端
            assert not done.wait(0.5)
        assert done.wait(10)
        thread.join()
        assert outcome == [None]
        assert writer.count_music_playlist_songs(pid) == 1

    def test_failed_block_releases_the_lock(self, real):
        make, users = real
        holder, writer = make(), make()
        uid = uuid4()
        users.append(uid)
        pid = holder.create_music_playlist(uid, "A").id

        with pytest.raises(RuntimeError), holder.lock_music_playlist(pid):
            raise RuntimeError("boom")

        thread, done, _ = self._run(lambda: writer.add_music_playlist_songs(pid, _rows(1)))
        assert done.wait(10)
        thread.join()

    @pytest.mark.parametrize(
        "no_write",
        [
            lambda repo, pid: repo.remove_music_playlist_songs(pid, [999999]),
            lambda repo, pid: repo.delete_music_playlist(pid, expected_version=9),
        ],
        ids=[
            "remove_unknown_ids",
            "delete_stale",
        ],
    )
    def test_no_write_paths_do_not_keep_the_lock(self, real, no_write):
        """沒有寫入的路徑（提早 return、輸入不符、版本過期）離開後，另一條連線要能立刻取得同一列的鎖。"""
        make, users = real
        first, second = make(), make()
        uid = uuid4()
        users.append(uid)
        pid = first.create_music_playlist(uid, "A").id
        first.add_music_playlist_songs(pid, _rows(1))

        try:
            no_write(first, pid)
        except ValueError, MusicPlaylistConflict:
            pass

        thread, done, outcome = self._run(lambda: second.add_music_playlist_songs(pid, _rows(1, "other")))
        assert done.wait(5), "第一條連線沒有放掉列鎖"
        thread.join()
        assert outcome == [None]

    def test_limit_is_checked_after_taking_the_lock(self, real, monkeypatch):
        make, users = real
        holder, writer = make(), make()
        monkeypatch.setattr(mp, "sqldb", writer)
        uid = uuid4()
        users.append(uid)
        playlist = holder.create_music_playlist(uid, "A")
        pid = playlist.id
        holder.add_music_playlist_songs(pid, _rows(mp.MAX_PLAYLIST_SONGS - 1))

        with holder.lock_music_playlist(pid):
            thread, done, outcome = self._run(
                lambda: mp.save_songs(writer.get_music_playlist_by_id(pid), _rows(1, "web"))
            )
            assert not done.wait(0.5)
            holder.add_music_playlist_songs(pid, _rows(1, "cmd"))  # 別的寫入先補滿
        assert done.wait(10)
        thread.join()
        assert isinstance(outcome[0], MusicCommandError)
        assert holder.count_music_playlist_songs(pid) == mp.MAX_PLAYLIST_SONGS

    def test_same_name_created_concurrently_is_a_command_error(self, real, monkeypatch):
        make, users = real
        holder, writer = make(), make()
        monkeypatch.setattr(mp, "sqldb", writer)
        uid = uuid4()
        users.append(uid)

        with holder.lock_music_playlist_names(uid):
            thread, done, outcome = self._run(lambda: mp.create_playlist(uid, "X"))
            assert not done.wait(0.5)
            holder.create_music_playlist(uid, "X")
        assert done.wait(10)
        thread.join()
        assert isinstance(outcome[0], MusicCommandError)
        assert [p.name for p in holder.get_music_playlists(uid)] == ["X"]

    def test_same_external_playlist_added_concurrently_syncs_instead_of_duplicating(self, real, monkeypatch):
        make, users = real
        holder, writer = make(), make()
        monkeypatch.setattr(mp, "sqldb", writer)
        uid = uuid4()
        users.append(uid)
        pid = holder.create_music_playlist(uid, "A").id

        with holder.lock_music_playlist(pid):
            thread, done, outcome = self._run(
                lambda: mp.add_extracted(
                    writer.get_music_playlist_by_id(pid),
                    _extracted(2, playlist_url="https://x/list", playlist_title="外部"),
                )
            )
            assert not done.wait(0.5)
            holder.import_music_playlist_source(pid, "https://x/list", "外部", _rows(2, "s"))
        assert done.wait(10)
        thread.join()
        assert isinstance(outcome[0], str) and outcome[0].startswith("此來源已存在，已同步")
        assert len(holder.get_music_playlist_sources(pid)) == 1


# ─── Song.extract ────────────────────────────────────────────────────────────


# ─── Cog 輔助函式 ────────────────────────────────────────────────────────────


class FakeVoiceClient:
    def __init__(self):
        self.channel = SimpleNamespace(members=[SimpleNamespace(bot=False)])
        self.played: list = []
        self.connected = True

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return bool(self.played)

    def is_paused(self):
        return False

    def is_recording(self):
        return False

    def play(self, source, after=None):
        self.played.append(source)


def _song(title: str) -> Song:
    return Song(
        f"https://example.com/{title}", None, title, requester=SimpleNamespace(id=1, mention="<@1>"), duration=100
    )


async def _fake_get_source(self, volume=0.5):
    return SimpleNamespace(title=self.title, cleanup=lambda: None)


@pytest.fixture
def fake_playback(monkeypatch):
    monkeypatch.setattr(Song, "get_source", _fake_get_source)
    guild_playing.clear()
    yield
    guild_playing.clear()


async def _noop_send(content=None, **kwargs):
    return None


@pytest.fixture
def mp_repo(repo, monkeypatch):
    """starlib.music_playlist 改用綁在測試交易上的 repository。"""
    monkeypatch.setattr(mp, "sqldb", repo)
    return repo


def _extracted(n: int, prefix: str = "s", **kwargs) -> mp.Extracted:
    return mp.Extracted(_rows(n, prefix), **kwargs)


class TestSaveSongs:
    def test_truncates_at_limit(self, mp_repo, user_id):
        playlist = mp_repo.create_music_playlist(user_id, "A")
        mp_repo.add_music_playlist_songs(playlist.id, _rows(mp.MAX_PLAYLIST_SONGS - 1))

        text = mp.save_songs(playlist, _rows(3, "new"))

        assert mp_repo.count_music_playlist_songs(playlist.id) == mp.MAX_PLAYLIST_SONGS
        assert "略過 2 首" in text


class TestAddExtracted:
    def test_external_playlist_creates_source_once_then_syncs(self, mp_repo, user_id):
        playlist = mp_repo.create_music_playlist(user_id, "A")
        extracted = _extracted(3, playlist_url="https://x/list", playlist_title="外部")

        first = mp.add_extracted(playlist, extracted)
        second = mp.add_extracted(playlist, _extracted(2, playlist_url="https://x/list", playlist_title="外部"))

        assert first.endswith("，之後可用 /playlist sync 同步外部歌單的更新")
        assert second == "此來源已存在，已同步：「外部」新增 0 首、移除 1 首"
        assert len(mp_repo.get_music_playlist_sources(playlist.id)) == 1
        assert mp_repo.count_music_playlist_songs(playlist.id) == 2

    def test_stale_version_leaves_nothing_behind(self, mp_repo, user_id):
        playlist = mp_repo.create_music_playlist(user_id, "A")
        mp_repo.add_music_playlist_songs(playlist.id, _rows(1))

        with pytest.raises(MusicPlaylistConflict):
            mp.add_extracted(playlist, _extracted(3, playlist_url="https://x/list"), expected_version=0)
        assert mp_repo.get_music_playlist_sources(playlist.id) == []
        assert mp_repo.count_music_playlist_songs(playlist.id) == 1


class TestSync:
    def test_counts_old_source_songs_as_free_room(self, mp_repo, user_id):
        """同步時舊的來源歌曲會被取代，計算上限時要扣回來。"""
        playlist = mp_repo.create_music_playlist(user_id, "A")
        source = mp_repo.import_music_playlist_source(playlist.id, "https://x/list", "外部", _rows(3, "old"))
        mp_repo.add_music_playlist_songs(playlist.id, _rows(mp.MAX_PLAYLIST_SONGS - 3, "manual"))

        [text] = mp.apply_sync(playlist, [mp.SourceFetch(source, _extracted(5))])

        assert "新增 3 首" in text and "略過 2 首" in text
        assert mp_repo.count_music_playlist_songs(playlist.id) == mp.MAX_PLAYLIST_SONGS

    def test_all_sources_in_one_write_and_failures_keep_songs(self, mp_repo, user_id):
        playlist = mp_repo.create_music_playlist(user_id, "A")
        a = mp_repo.import_music_playlist_source(playlist.id, "https://x/a", "甲", _rows(2, "a"))
        b = mp_repo.import_music_playlist_source(playlist.id, "https://x/b", "乙", _rows(2, "b"))
        before = _version(mp_repo, playlist.id)

        lines = mp.apply_sync(playlist, [mp.SourceFetch(a, _extracted(3, "a")), mp.SourceFetch(b, error="私人歌單")])

        assert lines == ["「甲」新增 1 首、移除 0 首", "「乙」同步失敗，保留原本的歌曲：私人歌單"]
        assert _version(mp_repo, playlist.id) == before + 1
        assert mp_repo.count_music_playlist_songs(playlist.id) == 5


# ─── 身分入口 ───────────────────────────────────────────────────────────────


def _identity(user_id: UUID | None = None) -> BotIdentity:
    return BotIdentity(user_id=user_id or uuid4(), is_formal=False, username=None, roles=(), suspended=False)


class _Responder:
    def __init__(self):
        self.messages: list[str] = []

    async def __call__(self, content=None, **kwargs):
        self.messages.append(content)


class TestIdentityEntry:
    def _autocomplete(self, value=""):
        ctx = SimpleNamespace(interaction=SimpleNamespace(user=SimpleNamespace(id=1)), value=value)
        return asyncio.run(music_cog._playlist_name_autocomplete(ctx))

    def test_autocomplete_lists_own_playlists(self, monkeypatch):
        identity = _identity()
        seen = {}

        async def fake_resolve(discord_id, *, create=True):
            seen["create"] = create
            return identity

        monkeypatch.setattr(music_cog, "resolve_identity", fake_resolve)
        monkeypatch.setattr(
            music_cog.sqldb,
            "get_music_playlists",
            lambda user_id: (
                [SimpleNamespace(name="晨跑"), SimpleNamespace(name="睡前")] if user_id == identity.user_id else []
            ),
        )

        assert self._autocomplete("晨") == ["晨跑"]
        assert seen["create"] is False
