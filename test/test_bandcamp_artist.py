"""``archive_artist``: the pauses, the stop and the resume of a stopped run."""
import importlib
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest

URL = "https://label.bandcamp.com"
ALBUMS = [f"{URL}/album/a{n}" for n in range(13)]


def _track(album, n):
    return SimpleNamespace(url=f"{album}/t{n}", title=f"song {n}", duration=100.0,
                           artist="x", album="y", track_num=n, image=None, stream=None)


bandcamp = None  # media_archivist.bandcamp over a fake py_bandcamp


class Pauses(threading.Event):
    """Records each pause and does not wait."""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def wait(self, timeout=None):
        self.events.append(timeout)
        return self.is_set()


@pytest.fixture(autouse=True)
def site(monkeypatch):
    """What was fetched and each pause, in order."""
    global bandcamp
    state = SimpleNamespace(events=[], albums=list(ALBUMS), stop_at=None,
                            tracks={url: [1, 2] for url in ALBUMS})

    def album(url):
        if url == state.stop_at:
            raise KeyboardInterrupt
        state.events.append(url)
        return SimpleNamespace(url=url, title=url, artist="x", image=None,
                               tracks=[_track(url, n) for n in state.tracks[url]])

    fake = ModuleType("py_bandcamp")
    fake.BandCamp = fake.BandcampTrack = SimpleNamespace
    fake.BandcampArtist = SimpleNamespace(from_url=lambda url: SimpleNamespace(
        albums=[SimpleNamespace(url=u) for u in state.albums]))
    fake.BandcampAlbum = SimpleNamespace(from_url=album)
    monkeypatch.setitem(sys.modules, "py_bandcamp", fake)
    monkeypatch.delitem(sys.modules, "media_archivist.bandcamp", raising=False)
    bandcamp = importlib.import_module("media_archivist.bandcamp")
    return state


def _archivist(site, tmp_path, **kwargs):
    kwargs.setdefault("stop_event", Pauses(site.events))
    return bandcamp.BandcampArchivist(db_path=str(tmp_path / "db.json"), **kwargs)


def _stopped_run(site, tmp_path, at):
    """A run that is interrupted when it reaches album number *at*."""
    site.stop_at = ALBUMS[at]
    with pytest.raises(KeyboardInterrupt):
        _archivist(site, tmp_path).archive_artist(URL)
    site.stop_at = None
    site.events.clear()


def test_five_albums_make_no_pause(site, tmp_path):
    site.albums = ALBUMS[:5]
    _archivist(site, tmp_path).archive_artist(URL)
    assert site.events == ALBUMS[:5]


def test_the_pauses_start_after_ten_albums(site, tmp_path):
    _archivist(site, tmp_path).archive_artist(URL)
    a = ALBUMS
    assert site.events == a[:10] + [2.0, a[10], 2.0, a[11], 2.0, a[12]]


def test_the_caller_sets_the_pause(site, tmp_path):
    _archivist(site, tmp_path, album_delay=7).archive_artist(URL)
    assert [e for e in site.events if e not in ALBUMS] == [7, 7, 7]


def test_a_stopped_watch_ends_within_a_second(site, tmp_path, monkeypatch):
    from media_archivist import subscriptions

    site.albums = [f"{URL}/album/b{n}" for n in range(30)]
    site.tracks = {url: [1] for url in site.albums}
    db = str(tmp_path / "db.json")
    subscriptions.add_subscription(db, URL, backend="bandcamp")
    monkeypatch.setattr(subscriptions, "_archivist_class",
                        lambda backend: bandcamp.BandcampArchivist)
    stop = threading.Event()
    watcher = threading.Thread(target=subscriptions.watch, daemon=True,
                               args=(db,), kwargs={"interval": 3600, "stop_event": stop})
    watcher.start()
    deadline = time.monotonic() + 10
    while len(site.events) < 10 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)  # in the first pause
    start = time.monotonic()
    stop.set()
    watcher.join(timeout=60)
    assert time.monotonic() - start < 1
    assert site.events == site.albums[:10]
    assert (tmp_path / "db.bandcamp-albums.json").exists()


def test_a_second_sync_finds_an_added_track(site, tmp_path):
    _archivist(site, tmp_path).archive_artist(URL)
    site.tracks[ALBUMS[0]] = [1, 2, 3]
    archivist = _archivist(site, tmp_path)
    archivist.archive_artist(URL)
    assert f"{ALBUMS[0]}/t3" in archivist.db
    assert not (tmp_path / "db.bandcamp-albums.json").exists()


def test_an_interrupted_run_fetches_only_the_rest(site, tmp_path):
    _stopped_run(site, tmp_path, 4)
    archivist = _archivist(site, tmp_path)
    archivist.archive_artist(URL)
    assert [e for e in site.events if e in ALBUMS] == ALBUMS[4:]
    assert len(archivist.db) == 26


def test_an_album_cut_in_the_middle_is_fetched_again(site, tmp_path, monkeypatch):
    archivist = _archivist(site, tmp_path)
    real = archivist._archive_track

    def stop(track, extra_data=None):
        if track.url == f"{ALBUMS[1]}/t2":
            raise KeyboardInterrupt
        return real(track, extra_data)

    monkeypatch.setattr(archivist, "_archive_track", stop)
    with pytest.raises(KeyboardInterrupt):
        archivist.archive_artist(URL)
    site.events.clear()
    _archivist(site, tmp_path).archive_artist(URL)
    assert [e for e in site.events if e in ALBUMS] == ALBUMS[1:]


@pytest.mark.parametrize("change", ["filters", "tracks"])
def test_new_filters_or_a_removed_track_fetch_again(site, tmp_path, change):
    _stopped_run(site, tmp_path, 4)
    kwargs = {}
    if change == "filters":
        kwargs["blacklisted_kwords"] = ["live"]
        expected = ALBUMS
    else:
        archivist = _archivist(site, tmp_path)
        del archivist.db[f"{ALBUMS[2]}/t1"]
        archivist.db.store()
        expected = [ALBUMS[2]] + ALBUMS[4:]
    _archivist(site, tmp_path, **kwargs).archive_artist(URL)
    assert [e for e in site.events if e in ALBUMS] == expected
