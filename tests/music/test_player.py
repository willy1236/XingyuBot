# type: ignore
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest
import yt_dlp

from starDiscord import music_player
from starDiscord.music_player import (
    LoopMode,
    MusicPlayer,
    Song,
    get_or_create_player,
    guild_playing,
)
from starlib.exceptions import MusicPlayingError

# ─── format_seconds ───────────────────────────────────────────────────────────


# ─── format_progress_bar ─────────────────────────────────────────────────────


# ─── MusicPlayer 狀態機（以假的 VoiceClient 驅動，不碰網路與 ffmpeg） ─────────────


class FakeVoiceClient:
    """模擬 pycord VoiceClient：stop()/disconnect() 會觸發 after 回呼。"""

    def __init__(self, members=None):
        # 預設頻道有一位真人聽眾
        self.channel = SimpleNamespace(members=list(members) if members is not None else [SimpleNamespace(bot=False)])
        self.connected = True
        self.played: list = []
        self._playing = False
        self._after = None

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self._playing

    def is_paused(self):
        return False

    def play(self, source, after=None):
        if not self.connected:
            raise RuntimeError("Not connected to voice.")
        self.played.append(source)
        self._playing = True
        self._after = after

    def stop(self):
        if self._playing:
            self._playing = False
            after, self._after = self._after, None
            after(None)

    def finish(self):
        """模擬歌曲自然播完。"""
        self.stop()

    async def disconnect(self, force=False):
        self.stop()
        self.connected = False


class FakeChannel:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, content=None, **kwargs):
        embed = kwargs.get("embed")
        self.sent.append(content if content is not None else embed.title)


def _song(title: str, requester_id: int = 1) -> Song:
    requester = SimpleNamespace(id=requester_id, mention=f"<@{requester_id}>")
    return Song(f"https://example.com/{title}", None, title, requester=requester)


async def _fake_get_source(self, volume=0.5):
    if self.title.startswith("bad"):
        raise MusicPlayingError(f"無法取得串流：{self.title}")
    return SimpleNamespace(title=self.title, cleanup=lambda: None)


async def _settle(seconds: float = 0.05):
    """讓 after 排入的背景協程跑完。"""
    await asyncio.sleep(seconds)


def _make_player(vc: FakeVoiceClient | None = None, guild_id: int = 1) -> MusicPlayer:
    ctx = SimpleNamespace(channel=FakeChannel(), guild=SimpleNamespace(id=guild_id))
    player = get_or_create_player(vc or FakeVoiceClient(), ctx, asyncio.get_running_loop())
    player.after_delay = 0
    player.leave_delay = 0.05
    return player


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(Song, "get_source", _fake_get_source)
    guild_playing.clear()
    yield
    guild_playing.clear()


class TestMusicPlayerLifecycle:
    def test_close_does_not_play_next_song(self):
        """/stop 時歌單還有歌：斷線觸發的 after 不應再播放或發「現在播放」。"""

        async def scenario():
            player = _make_player()
            player.add_song([_song("a"), _song("b")])
            await player.play_next()
            await player.close()
            await _settle()
            return player

        player = asyncio.run(scenario())
        assert [s.title for s in player.vc.played] == ["a"]
        assert player.channel.sent.count("現在播放") == 1
        assert "1" not in guild_playing

    def test_stale_player_replaced_when_voice_client_changes(self):
        """被踢出語音後重新連線，應建立綁定新連線的播放器。"""

        async def scenario():
            old = _make_player(FakeVoiceClient())
            old.add_song(_song("a"))
            new = _make_player(FakeVoiceClient())
            return old, new

        old, new = asyncio.run(scenario())
        assert new is not old
        assert old.closing and not old.playlist
        assert guild_playing["1"] is new

    def test_close_does_not_remove_other_player(self):
        async def scenario():
            old = _make_player()
            new = MusicPlayer(
                FakeVoiceClient(),
                SimpleNamespace(channel=FakeChannel(), guild=SimpleNamespace(id=1)),
                asyncio.get_running_loop(),
            )
            guild_playing["1"] = new
            await old.close()
            return new

        new = asyncio.run(scenario())
        assert guild_playing["1"] is new


class TestMusicPlayerPlayback:
    def test_unplayable_song_is_skipped(self):
        async def scenario():
            player = _make_player()
            player.add_song([_song("bad1"), _song("good")])
            await player.play_next()
            return player

        player = asyncio.run(scenario())
        assert [s.title for s in player.vc.played] == ["good"]
        assert "略過無法播放的歌曲：bad1" in player.channel.sent
        assert player.nowplaying.title == "good"

    def test_all_unplayable_songs_lead_to_leave(self):
        async def scenario():
            player = _make_player()
            player.add_song([_song("bad1"), _song("bad2")])
            await player.play_next()
            await _settle(0.15)
            return player

        player = asyncio.run(scenario())
        assert player.vc.played == []
        assert player.closing

    def test_loop_turns_off_after_repeated_quick_failures(self):
        async def scenario():
            player = _make_player()
            player.add_song(_song("a"))
            player.loop_mode = LoopMode.SONG
            await player.play_next()
            for _ in range(MusicPlayer.QUICK_FAIL_LIMIT):
                player.vc.finish()
                await _settle()
            return player

        player = asyncio.run(scenario())
        assert player.loop_mode is LoopMode.OFF
        assert "歌曲連續無法正常播放，已關閉循環" in player.channel.sent
        # 首播 + 失敗上限前的重播次數
        assert len(player.vc.played) == MusicPlayer.QUICK_FAIL_LIMIT

    def test_queue_loop_requeues_finished_songs(self):
        async def scenario():
            player = _make_player()
            player.add_song([_song("a"), _song("b")])
            player.loop_mode = LoopMode.QUEUE
            await player.play_next()
            for _ in range(2):
                player.vc.finish()
                await _settle()
            return player

        player = asyncio.run(scenario())
        assert [s.title for s in player.vc.played] == ["a", "b", "a"]
        assert [s.title for s in player.playlist] == ["b"]
        assert player.loop_mode is LoopMode.QUEUE

    def test_loop_stops_when_channel_empty(self):
        async def scenario():
            player = _make_player(FakeVoiceClient([SimpleNamespace(bot=True)]))
            player.add_song([_song("a"), _song("b")])
            player.loop_mode = LoopMode.QUEUE
            await player.play_next()
            player.vc.finish()
            await _settle()
            return player

        player = asyncio.run(scenario())
        assert [s.title for s in player.vc.played] == ["a"]
        assert player.closing
        assert not player.vc.connected
        assert "語音頻道已經沒有人，停止循環播放 掰掰~" in player.channel.sent


# ─── 音樂控制面板（Components V2） ─────────────────────────────────────────────


def _panel_items(view):
    container = view.children[0]
    return list(container.items), [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]


def _panel_text(view) -> str:
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


# ─── Song.from_url 解析（mock 掉 yt-dlp 擷取） ───────────────────────────────────


class TestSongFromUrlParsing:
    def test_playlist_skips_broken_entries(self, monkeypatch):
        playlist = {
            "entries": [
                None,
                {"_type": "url", "url": "https://www.youtube.com/watch?v=aaa", "title": "A", "duration": 100},
                {"_type": "url", "url": "https://www.youtube.com/watch?v=bbb", "title": "[Private video]"},
                {"webpage_url": "https://www.youtube.com/watch?v=ccc", "title": "C", "url": "https://stream/ccc"},
            ]
        }

        async def fake_extract(url, opts):
            assert opts["extract_flat"] == "in_playlist"
            assert opts["ignoreerrors"] is True
            return playlist

        monkeypatch.setattr(music_player, "_extract", fake_extract)
        songs, skipped = asyncio.run(Song.from_url("https://www.youtube.com/playlist?list=PL1"))

        assert [s.title for s in songs] == ["A", "C"]
        assert skipped == 2
        assert songs[0].source_path is None
        assert songs[0].url == "https://www.youtube.com/watch?v=aaa"
        assert songs[1].source_path == "https://stream/ccc"

    def test_single_failure_raises_download_error(self, monkeypatch):
        calls = []

        async def fake_extract(url, opts):
            calls.append(opts["ignoreerrors"])
            if opts["ignoreerrors"]:
                return None
            raise yt_dlp.utils.DownloadError("ERROR: Video unavailable")

        monkeypatch.setattr(music_player, "_extract", fake_extract)
        with pytest.raises(yt_dlp.utils.DownloadError):
            asyncio.run(Song.from_url("https://www.youtube.com/watch?v=zzz"))
        assert calls == [True, False]


# ─── Integration tests（實際網路擷取，驗證回傳資料結構） ────────────────────────
#
# 執行方式：
#   pytest tests/music/test_player.py -m integration                    ← 使用預設網址
#   pytest tests/music/test_player.py -m integration --url <你的網址>     ← 使用自訂網址
#
# --url 支援任何 yt-dlp 能處理的格式：
#   YouTube 單曲  https://www.youtube.com/watch?v=...
#   YouTube 歌單  https://www.youtube.com/playlist?list=...
#   Bilibili      https://www.bilibili.com/video/BV...
#   搜尋語法      ytsearch3:lofi music


_DEFAULT_SINGLE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
_DEFAULT_PLAYLIST_URL = "ytsearch3:lofi music study"
_DEFAULT_MIX_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw&list=RDjNQXAC9IVRw&start_radio=1"
