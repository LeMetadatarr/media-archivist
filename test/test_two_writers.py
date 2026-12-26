"""Two handles of one database: each ``store`` adds what its handle changed."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from mediavocab.models.signals import Signals

import media_archivist.canonicalize as canon
from media_archivist import storage
from media_archivist.index import Index
from media_archivist.models.canonical_record import QuarantineEntry
from media_archivist.storage import EnvelopeJsonStorage


@pytest.fixture(autouse=True)
def offline(monkeypatch):  # an empty list of providers means all of them
    monkeypatch.setattr(canon, "_select_providers", lambda names: [])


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
from media_archivist.storage import writing
with writing(sys.argv[1]):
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


def _files(path):
    folder = Path(path).parent
    # a write replaces the file, so its number shows a write of the same content
    return {p.name: (p.read_bytes(), p.stat().st_ino) for p in folder.iterdir()
            if p.suffix != ".lock"}


def _waiting_row(path):
    canon.canonicalize(path)
    row_id = next(iter(Index(path).view())).id
    canon.save_quarantine(path, canon.QuarantineSidecar(entries={row_id: QuarantineEntry(
        row_id=row_id, proposed_signals=Signals(title="Another"))}))
    return row_id


@pytest.mark.parametrize("write", [
    lambda path, row: canon.canonicalize(path),
    canon.quarantine_resolve,
    canon.quarantine_reject,
], ids=["canonicalize", "resolve", "reject"])
def test_a_busy_database_stops_a_run_before_it_writes(path, monkeypatch, write):
    row_id = _waiting_row(path)
    db = EnvelopeJsonStorage(path)
    db["c"] = _row("c")  # a row for canonicalize to file
    db.store()
    monkeypatch.setattr(storage, "WRITE_WAIT_S", 0.3)
    monkeypatch.setattr(canon, "RUN_WAIT_S", 0.3)
    other = subprocess.Popen([sys.executable, "-c", HOLD, path], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline() == "held\n"
        before = _files(path)
        with pytest.raises(storage.BusyError, match="Nothing was written"):
            write(path, row_id)
        assert _files(path) == before
    finally:
        other.kill()
        other.wait()
    assert write(path, row_id)  # the second try finds what the first one found


def test_the_command_says_that_the_database_is_busy(path):
    row_id = _waiting_row(path)
    command = ("import sys; from media_archivist import storage; storage.WRITE_WAIT_S = 0.3; "
               "from media_archivist.cli import main; raise SystemExit(main(sys.argv[1:]))")
    other = subprocess.Popen([sys.executable, "-c", HOLD, path], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline() == "held\n"
        done = subprocess.run([sys.executable, "-c", command, "quarantine-reject",
                               "--db-file", path, "--row-id", row_id],
                              capture_output=True, text=True, timeout=60)
    finally:
        other.kill()
        other.wait()
    assert done.returncode == 1 and "Traceback" not in done.stderr
    [line] = [x for x in done.stderr.splitlines() if x.startswith("error: ")]
    assert "is busy" in line


def test_a_load_reads_the_file_one_time(path, monkeypatch):
    parse, reads = storage._parse_database, []

    def written_during(file, text):
        reads.append(text)
        with open(file, "a") as f:
            f.write(" ")  # the file differs from what was read
        return parse(file, text)

    monkeypatch.setattr(storage, "_parse_database", written_during)
    db = EnvelopeJsonStorage(path)
    assert sorted(db) == ["a", "b"] and reads == [db._base]


@pytest.mark.parametrize("content", ["", "{}"])
def test_a_handle_keeps_its_rows_when_the_file_was_emptied(tmp_path, content):
    path = str(tmp_path / "db.json")  # no file of records beside it
    db = EnvelopeJsonStorage(path)
    db["a"] = _row("a")
    db.store()
    Path(path).write_text(content)
    db["b"] = _row("b")
    db.store()
    assert sorted(_rows(path)) == ["a", "b"]


@pytest.mark.parametrize("decide", [canon.quarantine_resolve, canon.quarantine_reject],
                         ids=["resolve", "reject"])
def test_the_lock_is_free_while_a_decision_loads(path, monkeypatch, decide):
    row_id = _waiting_row(path)
    monkeypatch.setattr(storage, "WRITE_WAIT_S", 0.3)
    taken = []

    def another_writer():
        with storage.writing(path):
            taken.append(True)

    def then_write(load):
        def loaded(*args):
            result = load(*args)
            thread = threading.Thread(target=another_writer)
            thread.start()
            thread.join()
            return result
        return loaded

    monkeypatch.setattr(canon, "load_canonical", then_write(canon.load_canonical))
    monkeypatch.setattr(canon, "_build_row_id_index", then_write(canon._build_row_id_index))
    assert decide(path, row_id)
    assert taken == [True, True]


def test_the_end_of_a_run_waits_longer_than_a_store(path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "WRITE_WAIT_S", 0.2)
    other = subprocess.Popen([sys.executable, "-c", HOLD, path], stdout=subprocess.PIPE, text=True)
    release = threading.Timer(1.0, other.kill)
    try:
        assert other.stdout.readline() == "held\n"
        release.start()
        canon.canonicalize(path)
    finally:
        release.cancel()
        other.kill()
        other.wait()
    assert _rows(path)["a"]["_meta"]["canonical_status"]
    [line] = [r.message for r in caplog.records if "waits up to" in r.message]
    assert "600 s" in line


@pytest.mark.parametrize("comment", ["", "// a note by hand\n", "# a note by hand\n"])
def test_comments_are_read_and_marks_inside_strings_stay(tmp_path, comment):
    path = str(tmp_path / "db.json")
    title = "https://x.test/a // b # c"
    db = EnvelopeJsonStorage(path)
    db["a"] = {**_row("a"), "title": title}
    db.store()
    Path(path).write_text(comment + Path(path).read_text())
    db = EnvelopeJsonStorage(path)
    assert db["a"]["title"] == title
    other = EnvelopeJsonStorage(path)
    other["b"] = _row("b")
    other.store()
    Path(path).write_text(comment + Path(path).read_text())
    db["c"] = _row("c")
    db.store()  # merges with a file that has the comment
    rows = _rows(path)
    assert sorted(rows) == ["a", "b", "c"] and rows["a"]["title"] == title
