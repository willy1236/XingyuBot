"""個人區的歌單（T-07）：假 auth server、假擷取，真實 PostgreSQL，交易結束後 rollback。"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from starlib import music_playlist as mp
from starlib.exceptions import MusicCommandError
from starlib.identity import BotIdentity
from starServer.dashboard import personal, personal_playlists
from tests.helpers.accounts import account
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

OWN = int(USER_ID)
HEADERS = {"Origin": FRONTEND}
BASE = "/dashboard/personal/playlists"


def _rows(n: int, prefix: str = "song") -> list[tuple[str, str, int | None]]:
    return [(f"https://example.com/{prefix}{i}", f"{prefix}{i}", 60 + i) for i in range(n)]


@pytest.fixture
def directory(dashboard_env):
    return dashboard_env.directory


@pytest.fixture
def identity(monkeypatch):
    state = {"result": None}

    async def fake(discord_id, *, create=True):
        if isinstance(state["result"], Exception):
            raise state["result"]
        return state["result"]

    monkeypatch.setattr(personal, "resolve_identity", fake)
    return state


@pytest.fixture
def extract(monkeypatch):
    """擷取結果依網址決定：results[url] 是 ExtractResult 風格的物件或 MusicCommandError。"""
    results: dict = {}

    async def fake(url, requester):
        assert requester is None
        result = results[url]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(personal_playlists, "extract_songs", fake)
    return results


def _result(n: int, prefix: str = "s", playlist_url=None, playlist_title=None, skipped=0):
    songs = [
        SimpleNamespace(url=f"https://example.com/{prefix}{i}", title=f"{prefix}{i}", duration=60) for i in range(n)
    ]
    return SimpleNamespace(songs=songs, skipped=skipped, playlist_url=playlist_url, playlist_title=playlist_title)


@pytest.fixture
def client(repo, identity, directory, extract, monkeypatch) -> TestClient:
    for module in (personal, personal_playlists, mp):
        monkeypatch.setattr(module, "sqldb", repo)
    app = make_app()
    c = TestClient(app, base_url="https://testserver", follow_redirects=False)
    make_session(repo)
    c.cookies.set("dashboard_session", "sid")
    return c


@pytest.fixture
def account_id(directory):
    """session 的 Discord 連結了析域帳號，工具類資料用這個 ID。"""
    acc_id = uuid4()
    directory.accounts[OWN] = account(acc_id)
    return acc_id


@pytest.fixture
def mine(repo, account_id):
    playlist = repo.create_music_playlist(account_id, "我的歌")
    repo.add_music_playlist_songs(playlist.id, _rows(3))
    repo.session.refresh(playlist)
    return playlist


def post(client, path, **body):
    return client.post(f"{BASE}{path}", json=body, headers=HEADERS)


class TestRead:
    def test_others_playlist_is_404(self, client, repo, account_id):
        other = repo.create_music_playlist(uuid4(), "別人的")

        res = client.get(f"{BASE}/{other.id}")

        assert (res.status_code, res.json()) == (404, {"error": "not_found"})
        assert client.get(f"{BASE}/999999999").status_code == 404


class TestWriteAccess:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("DELETE", "/1?version=0", None),
        ],
    )
    def test_without_account_every_write_is_rejected(self, client, identity, repo, method, path, body):
        temp = uuid4()
        identity["result"] = BotIdentity(temp, False, None, (), False)
        playlist = repo.create_music_playlist(temp, "舊的")
        path = path.replace("/1", f"/{playlist.id}", 1)

        res = client.request(method, f"{BASE}{path}", json=body, headers=HEADERS)

        assert (res.status_code, res.json()) == (403, {"error": "domalyze_required"})
        assert repo.get_music_playlist(temp, "舊的") is not None

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("PATCH", "", {"name": "x", "version": 0}),
            ("DELETE", "?version=0", None),
        ],
    )
    def test_others_playlist_cannot_be_written(self, client, repo, account_id, extract, method, path, body):
        other = repo.create_music_playlist(uuid4(), "別人的")
        repo.add_music_playlist_songs(other.id, _rows(2))
        extract["https://u"] = _result(1)

        res = client.request(method, f"{BASE}/{other.id}{path}", json=body, headers=HEADERS)

        assert (res.status_code, res.json()) == (404, {"error": "not_found"})
        assert repo.count_music_playlist_songs(other.id) == 2
        assert repo.get_music_playlist_by_id(other.id).name == "別人的"


class TestCreateRenameDelete:
    def test_create_then_visible_to_commands(self, client, repo, account_id):
        res = post(client, "", name="  新歌單 ")

        assert res.status_code == 200
        assert res.json()["playlist"]["name"] == "新歌單"
        assert repo.get_music_playlist(account_id, "新歌單") is not None

    def test_delete_with_stale_version_is_conflict_with_latest(self, client, mine, repo):
        repo.add_music_playlist_songs(mine.id, _rows(1, "cmd"))

        res = client.delete(f"{BASE}/{mine.id}?version=1", headers=HEADERS)

        assert res.status_code == 409
        body = res.json()
        assert body["error"] == "conflict" and body["deleted"] is False
        assert body["current"]["version"] == 2 and len(body["current"]["songs"]) == 4
        assert repo.get_music_playlist_by_id(mine.id) is not None


class TestSync:
    @pytest.fixture
    def with_sources(self, mine, repo):
        a = repo.import_music_playlist_source(mine.id, "https://u/a", "甲", _rows(2, "a"))
        b = repo.import_music_playlist_source(mine.id, "https://u/b", "乙", _rows(2, "b"))
        return a, b

    def test_manual_songs_survive_sync(self, client, mine, with_sources, extract, repo):
        extract["https://u/a"] = _result(3, "a")
        extract["https://u/b"] = MusicCommandError("私人歌單")
        version = repo.get_music_playlist_by_id(mine.id).version

        res = post(client, f"/{mine.id}/sync", version=version)

        body = res.json()
        assert body["messages"] == ["「甲」新增 1 首、移除 0 首", "「乙」同步失敗，保留原本的歌曲：私人歌單"]
        titles = [s["title"] for s in body["playlist"]["songs"]]
        assert titles[:3] == ["song0", "song1", "song2"] and len(titles) == 3 + 3 + 2
        assert body["playlist"]["version"] == version + 1

    def test_command_change_during_fetch_is_conflict(self, client, mine, with_sources, extract, repo):
        version = repo.get_music_playlist_by_id(mine.id).version
        extract["https://u/a"] = _result(3, "a")
        extract["https://u/b"] = _result(3, "b")
        repo.add_music_playlist_songs(mine.id, _rows(1, "cmd"))

        res = post(client, f"/{mine.id}/sync", version=version)

        assert res.status_code == 409
        assert len(repo.get_music_playlist_songs(mine.id)) == 3 + 2 + 2 + 1
