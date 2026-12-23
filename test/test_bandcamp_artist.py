"""``archive_artist`` pauses between albums and does not fetch one twice."""
import importlib
import sys
from types import ModuleType, SimpleNamespace

import pytest

URL = "https://label.bandcamp.com"
ALBUMS = [f"{URL}/album/a{n}" for n in range(3)]


def _track(album, n):
    return SimpleNamespace(url=f"{album}/t{n}", title=f"song {n}", duration=100.0,
                           artist="x", album="y", track_num=n, image=None, stream=None)


bandcamp = None  # media_archivist.bandcamp over a fake py_bandcamp


@pytest.fixture(autouse=True)
def site(monkeypatch):
    """What was fetched and each pause, in order."""
    events, broken = [], set()

    def album(url):
        events.append(url)
        if url in broken:
            raise OSError("cut")
        return SimpleNamespace(url=url, title=url, artist="x", image=None,
                               tracks=[_track(url, 1), _track(url, 2)])

    global bandcamp
    artist = SimpleNamespace(albums=[SimpleNamespace(url=u) for u in ALBUMS])
    fake = ModuleType("py_bandcamp")
    fake.BandCamp = fake.BandcampTrack = SimpleNamespace
    fake.BandcampArtist = SimpleNamespace(from_url=lambda url: artist)
    fake.BandcampAlbum = SimpleNamespace(from_url=album)
    monkeypatch.setitem(sys.modules, "py_bandcamp", fake)
    monkeypatch.delitem(sys.modules, "media_archivist.bandcamp", raising=False)
    bandcamp = importlib.import_module("media_archivist.bandcamp")
    monkeypatch.setattr("time.sleep", events.append)
    return SimpleNamespace(events=events, broken=broken)


def _archivist(tmp_path, **kwargs):
    return bandcamp.BandcampArchivist(db_path=str(tmp_path / "db.json"), **kwargs)


def test_a_pause_stands_between_albums_only(site, tmp_path):
    _archivist(tmp_path).archive_artist(URL)
    a, b, c = ALBUMS
    assert site.events == [a, 2.0, b, 2.0, c]


def test_the_caller_sets_the_pause(site, tmp_path):
    _archivist(tmp_path, album_delay=7).archive_artist(URL)
    assert site.events[1::2] == [7, 7]


def test_an_interrupted_run_fetches_only_the_rest(site, tmp_path):
    a, b, c = ALBUMS
    site.broken.add(b)
    _archivist(tmp_path).archive_artist(URL)
    site.broken.clear()
    site.events.clear()
    archivist = _archivist(tmp_path)
    archivist.archive_artist(URL)
    assert site.events == [b]
    assert len(archivist.db) == 6


def test_an_album_cut_in_the_middle_is_fetched_again(site, tmp_path, monkeypatch):
    archivist = _archivist(tmp_path)
    real = archivist._archive_track

    def stop(track, extra_data=None):
        if track.url == f"{ALBUMS[1]}/t2":
            raise KeyboardInterrupt
        return real(track, extra_data)

    monkeypatch.setattr(archivist, "_archive_track", stop)
    with pytest.raises(KeyboardInterrupt):
        archivist.archive_artist(URL)
    site.events.clear()
    _archivist(tmp_path).archive_artist(URL)
    assert site.events == [ALBUMS[1], 2.0, ALBUMS[2]]


@pytest.mark.parametrize("change", ["filters", "tracks"])
def test_new_filters_or_a_removed_track_fetch_again(site, tmp_path, change):
    archivist = _archivist(tmp_path)
    archivist.archive_artist(URL)
    site.events.clear()
    if change == "filters":
        _archivist(tmp_path, blacklisted_kwords=["live"]).archive_artist(URL)
        assert site.events[0::2] == ALBUMS
    else:
        del archivist.db[f"{ALBUMS[2]}/t1"]
        archivist.db.store()
        _archivist(tmp_path).archive_artist(URL)
        assert site.events == [ALBUMS[2]]
