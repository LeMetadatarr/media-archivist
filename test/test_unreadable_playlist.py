"""A playlist that tutubo cannot read does not end the run or the call. No network."""
import logging

import pytest
import requests
from tutubo.backoff import BackedOff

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
    def __init__(self, name, ids, broken=None):
        self.title, self.ids, self.broken = name, ids, broken
        self.playlist_url = f"https://www.youtube.com/playlist?list={name}"

    @property
    def videos(self):
        yield from map(Video, self.ids)
        if self.broken:
            raise self.broken


def unreadable():
    return ListingError("a playlist page holds no known list")


def refused(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"HTTP {status}", response=response)


def archive(tmp_path, monkeypatch, playlists):
    class Channel:
        def __init__(self, url):
            self.playlists = playlists

    monkeypatch.setattr(youtube_mod, "Channel", Channel)
    archivist = youtube_mod.YoutubeArchivist(db_path=str(tmp_path / "db.json"))
    archivist.archive_channel_playlists("https://www.youtube.com/@x")
    return archivist


def test_a_bot_check_pause_is_raised(tmp_path, monkeypatch):
    pause = BackedOff("listing", 2e9, "bot check")
    with pytest.raises(BackedOff):
        archive(tmp_path, monkeypatch, [Playlist("a", [], broken=pause), Playlist("b", ["bbbbbbbbbbb"])])


def test_when_no_playlist_is_read_the_last_error_is_raised(tmp_path, monkeypatch):
    last = unreadable()
    with pytest.raises(ListingError) as caught:
        archive(tmp_path, monkeypatch, [Playlist("a", [], broken=unreadable()), Playlist("b", [], broken=last)])
    assert caught.value is last


@pytest.mark.parametrize("status", [404, 410])
def test_a_deleted_playlist_is_skipped(tmp_path, monkeypatch, status, caplog):
    archivist = archive(tmp_path, monkeypatch, [Playlist("gone", [], broken=refused(status)),
                                                Playlist("b", ["bbbbbbbbbbb"])])
    assert len(archivist.video_urls) == 1 and "list=gone" in caplog.text


@pytest.mark.parametrize("error", [refused(500), requests.Timeout("slow")], ids=["500", "timeout"])
def test_an_outage_is_raised(tmp_path, monkeypatch, error):
    with pytest.raises(type(error)):
        archive(tmp_path, monkeypatch, [Playlist("a", [], broken=error), Playlist("b", ["bbbbbbbbbbb"])])


def test_an_error_of_a_video_is_not_a_skipped_playlist(tmp_path, monkeypatch):
    def fail(self, video, meta=None):
        raise RuntimeError("the database")

    monkeypatch.setattr(youtube_mod.YoutubeArchivist, "archive_video", fail)
    with pytest.raises(RuntimeError, match="the database"):
        archive(tmp_path, monkeypatch, [Playlist("a", ["aaaaaaaaaaa"])])


def test_one_unreadable_playlist_is_skipped(tmp_path, monkeypatch, caplog):
    class Channel:
        def __init__(self, url):
            self.playlists = [Playlist("first", ["aaaaaaaaaaa"]),
                              Playlist("broken", ["bbbbbbbbbbb"], broken=unreadable()),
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


def test_playlist_info_raises_a_bot_check_pause(monkeypatch):
    class Paused(Info):
        @property
        def thumbnail_url(self):
            raise BackedOff("listing", 2e9, "bot check")

    client = ytclient.YouTubeClient()
    monkeypatch.setattr(client, "playlist", Paused)
    with pytest.raises(ytclient.YouTubeError):
        client.playlist_info("https://www.youtube.com/playlist?list=PL1")


def test_a_bot_page_of_the_stealth_session_is_raised(tmp_path, monkeypatch):
    page = RuntimeError("bot challenge served")
    with pytest.raises(RuntimeError, match="bot challenge"):
        archive(tmp_path, monkeypatch, [Playlist("a", ["aaaaaaaaaaa"]), Playlist("b", [], broken=page)])
