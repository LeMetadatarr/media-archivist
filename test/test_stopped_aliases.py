"""After a run that stops between its writes, each alias leads where a whole run sends it."""
from __future__ import annotations

import itertools
import socket

import pytest

import media_archivist.canonicalize as canon
from media_archivist import rekey
from media_archivist.storage import EnvelopeJsonStorage

MEDIA = ["movie", "music", "tv"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise OSError("network blocked")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    # an empty list of providers means all of them
    monkeypatch.setattr(canon, "_select_providers", lambda names: [])


def _video(path, key, medium):
    db = EnvelopeJsonStorage(path)
    db[key] = {"source": "youtube", "url": key, "title": "Intro", "author": "A", "duration": 100,
               "_meta": {"medium": medium}}
    db.store()


class Stop(BaseException):
    pass


def _last_run_stops(path, monkeypatch, media):
    """``v`` changes its medium two times, ``w`` takes the middle one in the last run."""
    first, middle, last = media
    _video(path, "v", first)
    canon.canonicalize(path)
    _video(path, "v", middle)
    canon.canonicalize(path)
    _video(path, "v", last)
    _video(path, "w", middle)
    save = canon.save_canonical

    def stop_after(*args):
        save(*args)
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", stop_after)
        with pytest.raises(Stop):
            canon.canonicalize(path)


def _aliases(path):
    records = canon.load_canonical(path).records
    return rekey.load_aliases(path, records)


@pytest.mark.parametrize("media", itertools.product(MEDIA, repeat=3), ids="-".join)
def test_a_stopped_run_ends_as_a_whole_one(tmp_path, monkeypatch, media):
    whole, stopped = str(tmp_path / "whole" / "db.json"), str(tmp_path / "stopped" / "db.json")
    for path in (whole, stopped):
        (tmp_path / path).parent.mkdir()
    with monkeypatch.context() as patch:  # the same steps, and nothing stops
        patch.setattr(canon, "save_canonical", canon.save_canonical)
        _video(whole, "v", media[0])
        canon.canonicalize(whole)
        _video(whole, "v", media[1])
        canon.canonicalize(whole)
        _video(whole, "v", media[2])
        _video(whole, "w", media[1])
        canon.canonicalize(whole)
    _last_run_stops(stopped, monkeypatch, media)
    assert _aliases(stopped) == _aliases(whole)  # before any further run
    for path in (whole, stopped):
        canon.canonicalize(path)
    assert _aliases(stopped) == _aliases(whole)


def test_a_decision_after_a_stopped_run_keeps_the_aliases(tmp_path, monkeypatch):
    path = str(tmp_path / "db.json")
    _last_run_stops(path, monkeypatch, ("movie", "music", "tv"))
    before = _aliases(path)
    with rekey.one_at_a_time(path):  # every writer of the records comes here
        sidecar = canon.load_canonical(path)
        next(iter(sidecar.records.values())).touch()
        canon.save_canonical(path, sidecar)
    assert _aliases(path) == before
