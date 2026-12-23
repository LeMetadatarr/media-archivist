"""A playlist that tutubo cannot read does not end the run or the call. No network."""
import logging

import pytest

from media_archivist import youtube as youtube_mod
from media_archivist import ytclient


class ListingError(RuntimeError):
    """What tutubo raises for a page of another layout; older releases have no such class."""


class Video:
    def __init__(self, video_id):
        self.video_id, self.title = video_id, video_id
        self.watch_url = f"https://www.youtube.com/watch?v={video_id}"
        self.thumbnail_url = ""


class Playlist:
    def __init__(self, name, ids, broken=False):
        self.title, self.ids, self.broken = name, ids, broken
        self.playlist_url = f"https://www.youtube.com/playlist?list={name}"

    @property
    def videos(self):
        yield from map(Video, self.ids)
        if self.broken:
            raise ListingError("a playlist page holds no known list")


def test_one_unreadable_playlist_is_skipped(tmp_path, monkeypatch, caplog):
    class Channel:
        def __init__(self, url):
            self.playlists = [Playlist("first", ["aaaaaaaaaaa"]),
                              Playlist("broken", ["bbbbbbbbbbb"], broken=True),
                              Playlist("last", ["ccccccccccc"])]

    monkeypatch.setattr(youtube_mod, "Channel", Channel)
    archivist = youtube_mod.YoutubeArchivist(db_path=str(tmp_path / "db.json"))
    archivist.archive_channel_playlists("https://www.youtube.com/@x")

    assert sorted(url[-11:] for url in archivist.video_urls) == ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("playlist?list=broken" in w for w in warnings)


class Info:
    title = "Name"

    def __init__(self, url):
        self.playlist_url = url

    @property
    def thumbnail_url(self):
        raise ListingError("a playlist page holds no known list")


def test_playlist_info_keeps_the_title_without_a_picture(monkeypatch, caplog):
    client = ytclient.YouTubeClient()
    monkeypatch.setattr(client, "playlist", Info)
    url = "https://www.youtube.com/playlist?list=PL1"
    assert client.playlist_info(url) == {"title": "Name", "thumbnail": None}
    assert url in caplog.text


def test_playlist_info_still_fails_without_the_page(monkeypatch):
    class Down(Info):
        @property
        def title(self):
            raise ListingError("a page without data")

    client = ytclient.YouTubeClient()
    monkeypatch.setattr(client, "playlist", Down)
    with pytest.raises(ytclient.YouTubeError):
        client.playlist_info("https://www.youtube.com/playlist?list=PL1")
