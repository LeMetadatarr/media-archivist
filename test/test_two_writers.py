"""Two handles of one database: each ``store`` adds what its handle changed."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

import media_archivist.canonicalize as canon
from media_archivist import storage
from media_archivist.storage import EnvelopeJsonStorage


def _row(url, **fields):
    return {"source": "bandcamp", "url": url, "title": url, **fields}


def _rows(path):
    return dict(EnvelopeJsonStorage(path))


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    for url in ("a", "b"):
        db[url] = _row(url)
    db.store()
    return path


@pytest.mark.parametrize("new", [True, False], ids=["a new file", "a file with rows"])
def test_two_writers_keep_both_rows(tmp_path, path, new):
    path = str(tmp_path / "new.json") if new else path
    first, second = EnvelopeJsonStorage(path), EnvelopeJsonStorage(path)
    first["u1"], second["u2"] = _row("u1"), _row("u2")
    for _ in range(2):  # a later store of a handle takes nothing back
        first.store()
        second.store()
        assert {"u1", "u2"} <= set(_rows(path))


def test_a_removed_and_a_changed_row_stay_so(path):
    first, second = EnvelopeJsonStorage(path), EnvelopeJsonStorage(path)
    del first["a"]
    second["b"]["title"] = "B"
    first.store()
    second.store()
    second.store()
    assert _rows(path) == {"b": _row("b", title="B")}
    first.store()  # it did not change "b"
    assert _rows(path) == {"b": _row("b", title="B")}


def test_two_writers_of_one_row_keep_both_fields(path):
    first, second = EnvelopeJsonStorage(path), EnvelopeJsonStorage(path)
    first["a"]["artist"] = "Nirvana"
    second["a"]["_meta"] = {"canonical_id": "x"}
    second["a"]["title"] = "second"
    first["a"]["title"] = "first"
    second.store()
    first.store()
    assert _rows(path)["a"] == _row("a", title="first", artist="Nirvana",
                                    _meta={"canonical_id": "x"})


def test_the_source_mix_counts_every_row(path):
    first, second = EnvelopeJsonStorage(path), EnvelopeJsonStorage(path)
    first["u1"], second["u2"] = _row("u1"), _row("u2")
    first.store()
    second.store()
    with open(path) as f:
        assert json.load(f)["_meta"]["source_mix"] == {"bandcamp": 4}


HOLD = """
import sys, time
from media_archivist.storage import _writing
with _writing(sys.argv[1]):
    print("held", flush=True)
    time.sleep(60)
"""


def test_a_writer_waits_for_another_process_and_gives_up(path, monkeypatch):
    monkeypatch.setattr(storage, "WRITE_WAIT_S", 0.3)
    db = EnvelopeJsonStorage(path)
    db["u1"] = _row("u1")
    other = subprocess.Popen([sys.executable, "-c", HOLD, path], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline() == "held\n"
        with pytest.raises(storage.BusyError, match="another process is writing it"):
            db.store()
        assert "u1" not in _rows(path)
    finally:
        other.kill()
        other.wait()
    db.store()  # the lock of a dead process is free
    assert "u1" in _rows(path)


def test_an_unreadable_file_is_not_written_over(path):
    db = EnvelopeJsonStorage(path)
    with open(path, "w") as f:
        f.write('{"half')
    with pytest.raises(ValueError):
        db.store()
    with open(path) as f:
        assert f.read() == '{"half'


def test_a_row_added_during_canonicalize_stays(path, monkeypatch):
    stamp = canon._canonicalize_one

    def add_a_row_first(entry, *args, **kwargs):
        other = EnvelopeJsonStorage(path)
        other["late"] = _row("late")
        other.store()
        return stamp(entry, *args, **kwargs)

    monkeypatch.setattr(canon, "_canonicalize_one", add_a_row_first)
    canon.canonicalize(path, providers=[])
    rows = _rows(path)
    assert sorted(rows) == ["a", "b", "late"]
    assert rows["a"]["_meta"]["canonical_status"]
