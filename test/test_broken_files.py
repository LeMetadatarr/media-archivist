"""A file of a database that cannot be read is named, and never written over."""
from __future__ import annotations

import logging
import os

import pytest
from mediavocab.models.signals import Signals

from media_archivist import collections, subscriptions
from media_archivist.canonicalize import (canonicalize, quarantine_reject, quarantine_resolve,
                                          save_quarantine)
from media_archivist.cli import main
from media_archivist.dedupe import read_links_sidecar
from media_archivist.index_migrations import m0002_import_json as m0002
from media_archivist.models.canonical_record import QuarantineEntry, QuarantineSidecar
from media_archivist.storage import BrokenFileError, EnvelopeJsonStorage

BROKEN = {
    "truncated": lambda b: b[:len(b) // 2],
    "emptied": lambda b: b"",
    "another encoding": lambda b: b"\xff\xfe" + b,
    "not an object": lambda b: b"[1, 2]",
    "too deep": lambda b: b"[" * 100_000,
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr("media_archivist.canonicalize._select_providers", lambda names: [])


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "db.json"
    db = EnvelopeJsonStorage(str(path))
    db["u"] = {"source": "bandcamp", "url": "u", "title": "A", "artist": "B"}
    db.store()
    canonicalize(str(path))
    save_quarantine(str(path), QuarantineSidecar(entries={
        "row": QuarantineEntry(row_id="row", conflicts=[], proposed_signals=Signals(title="A"))}))
    return path


def _files(path):
    return {p.name: p.read_bytes() for p in path.parent.iterdir() if p.suffix != ".lock"}


def _add_a_row(path):
    db = EnvelopeJsonStorage(str(path))
    db["v"] = {"source": "bandcamp", "url": "v", "title": "C"}
    db.store()


WRITERS = {
    "store": _add_a_row,
    "canonicalize": lambda p: canonicalize(str(p)),
    "resolve": lambda p: quarantine_resolve(str(p), "row"),
    "reject": lambda p: quarantine_reject(str(p), "row"),
}


@pytest.mark.parametrize("write", WRITERS.values(), ids=WRITERS)
@pytest.mark.parametrize("broken", BROKEN.values(), ids=BROKEN)
def test_a_broken_database_is_not_written_over(path, broken, write):
    path.write_bytes(broken(path.read_bytes()))
    before = _files(path)
    with pytest.raises(BrokenFileError, match=r"db\.json cannot be read.*Put back a copy"):
        write(path)
    assert _files(path) == before


@pytest.mark.parametrize("broken", BROKEN.values(), ids=BROKEN)
def test_a_handle_does_not_write_over_a_file_that_broke_after_the_load(path, broken):
    db = EnvelopeJsonStorage(str(path))
    path.write_bytes(broken(path.read_bytes()))
    before = path.read_bytes()
    with pytest.raises(BrokenFileError):
        db.store()
    assert path.read_bytes() == before


@pytest.mark.parametrize("content", [None, b"", b"{}", b"\n"], ids=["missing", "empty", "{}", "blank"])
def test_a_new_database_stays_usable(tmp_path, content):
    path = tmp_path / "db.json"
    if content is not None:
        path.write_bytes(content)
    subscriptions.save_subscriptions(str(path), subscriptions.SubscriptionSidecar())
    _add_a_row(path)
    assert list(EnvelopeJsonStorage(str(path))) == ["v"]


def test_the_error_names_the_copies(path):
    (path.parent / "db.json.before-permanent-ids.bak").write_bytes(path.read_bytes())
    path.write_bytes(b"")
    with pytest.raises(BrokenFileError, match=r"db\.json\.before-permanent-ids\.bak"):
        EnvelopeJsonStorage(str(path))


def test_no_copy_is_made_of_a_broken_database(path):
    for suffix in (".aliases.json", ".titles.json"):  # a conversion is due
        path.with_suffix(suffix).unlink()
    path.write_bytes(path.read_bytes()[:40])
    before = _files(path)
    with pytest.raises(BrokenFileError):
        canonicalize(str(path))
    assert _files(path) == before


SIDECARS = ["canonical", "quarantine", "entities", "aliases", "titles"]


@pytest.mark.parametrize("name", SIDECARS)
@pytest.mark.parametrize("broken", BROKEN.values(), ids=BROKEN)
def test_a_broken_sidecar_stops_the_run(path, broken, name):
    sidecar = path.with_suffix(f".{name}.json")
    sidecar.write_bytes(broken(sidecar.read_bytes()))
    before = _files(path)
    with pytest.raises(BrokenFileError, match=rf"db\.{name}\.json cannot be read"):
        canonicalize(str(path))
    assert _files(path) == before


@pytest.mark.parametrize("name, read", [
    ("links", read_links_sidecar),
    ("subscriptions", subscriptions.load_subscriptions),
    ("collections", collections.load_collections),
])
@pytest.mark.parametrize("broken", [BROKEN["truncated"], BROKEN["another encoding"],
                                    BROKEN["not an object"], BROKEN["too deep"]])
def test_a_broken_small_sidecar_is_named(path, name, read, broken):
    sidecar = path.with_suffix(f".{name}.json")
    sidecar.write_bytes(broken(b'{"version": 1}'))
    before = sidecar.read_bytes()
    with pytest.raises(BrokenFileError, match=rf"db\.{name}\.json cannot be read"):
        read(str(path))
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize("command", [
    ["canonicalize"], ["quarantine-reject", "--row-id", "row"], ["quarantine-list"],
])
def test_the_command_exits_1_with_one_line(path, capsys, caplog, command):
    path.write_bytes(path.read_bytes()[:40])
    before = path.read_bytes()
    with caplog.at_level(logging.CRITICAL):
        assert main([command[0], "--db-file", str(path), *command[1:]]) == (
            0 if command == ["quarantine-list"] else 1)
    if command != ["quarantine-list"]:  # the list reads the sidecar alone
        [line] = [x for x in capsys.readouterr().err.splitlines() if x.startswith("error: ")]
        assert "db.json cannot be read" in line
    assert path.read_bytes() == before


def test_an_import_does_not_write_over(path, tmp_path, capsys):
    rows = tmp_path / "rows.jsonl"
    rows.write_text('{"source": "bandcamp", "url": "w", "title": "D"}\n')
    path.write_bytes(path.read_bytes()[:40])
    before = path.read_bytes()
    assert main(["import", "--db-file", str(path), str(rows)]) == 1
    assert path.read_bytes() == before


def test_the_server_answers_409_and_writes_nothing(path):
    testclient = pytest.importorskip("fastapi.testclient")
    from media_archivist.server.app import create_app

    client = testclient.TestClient(create_app(str(path)))
    path.write_bytes(path.read_bytes()[:40])
    before = path.read_bytes()
    for answer in (client.post("/quarantine/row/accept"), client.get("/entries")):
        assert answer.status_code == 409, answer.text
        assert "cannot be read" in answer.json()["detail"]
    page = client.post("/ui/canonicalize")
    assert page.status_code == 400 and "cannot be read" in page.text
    assert path.read_bytes() == before


def test_each_broken_task_ledger_is_kept_and_the_good_backup_stays(tmp_path):
    pytest.importorskip("fastapi")
    from media_archivist.models.api import ArchiveRequest
    from media_archivist.server.scheduler import TaskStore

    db, ledger = str(tmp_path / "db.json"), tmp_path / "db.tasks.json"
    first = TaskStore(db)
    first.add(ArchiveRequest(url="https://example.com/a"))
    first.add(ArchiveRequest(url="https://example.com/b"))
    backup = (tmp_path / "db.tasks.json.bak").read_bytes()
    ledger.write_bytes(b'{"half')
    assert len(TaskStore(db).tasks) == 1  # from the backup
    assert (tmp_path / "db.tasks.json.bak").read_bytes() == backup
    ledger.write_bytes(b'{"other')
    TaskStore(db)
    assert (tmp_path / "db.tasks.json.broken").read_bytes() == b'{"half'
    assert (tmp_path / "db.tasks.json.broken.2").read_bytes() == b'{"other'
    assert len(TaskStore(db).tasks) == 1


def test_a_task_ledger_without_read_permission_does_not_stop_the_start(tmp_path):
    pytest.importorskip("fastapi")
    from media_archivist.server.scheduler import TaskStore

    ledger = tmp_path / "db.tasks.json"
    ledger.write_text("{}")
    ledger.chmod(0)
    if os.access(ledger, os.R_OK):
        pytest.skip("this user reads a file without read permission")
    TaskStore(str(tmp_path / "db.json"))
    assert (tmp_path / "db.tasks.json.broken").stat().st_size == 2


@pytest.mark.parametrize("name", SIDECARS)
def test_a_conversion_copies_no_set_with_a_broken_file(path, name):
    for suffix in (".titles.json",) if name == "aliases" else (".aliases.json", ".titles.json"):
        path.with_suffix(suffix).unlink(missing_ok=True)  # a conversion is due
    path.with_suffix(f".{name}.json").write_bytes(b'{"half')
    before = _files(path)
    with pytest.raises(BrokenFileError):
        canonicalize(str(path))
    assert _files(path) == before and not list(path.parent.glob("*.bak"))


def test_only_copies_that_can_be_read_are_named(path):
    good = path.read_bytes()
    (path.parent / "db.json.bak").write_bytes(good)
    (path.parent / "db.json.before-permanent-ids.bak").write_bytes(good[:40])
    (path.parent / ".snapshots").mkdir()
    (path.parent / ".snapshots" / "20260101T000000.json").write_bytes(good)
    path.write_bytes(good[:40])
    with pytest.raises(BrokenFileError) as error:
        EnvelopeJsonStorage(str(path))
    assert str(error.value).endswith("db.json.bak, the snapshots in .snapshots/.")

    path.write_bytes(good)
    sidecar = path.with_suffix(".canonical.json")
    (path.parent / "db.canonical.json.before-permanent-ids.bak").write_bytes(b"[1")
    sidecar.write_bytes(b"[1")
    with pytest.raises(BrokenFileError, match=r"from your backup\.$"):
        canonicalize(str(path))


@pytest.mark.parametrize("name, content", [
    ("titles", b'{"title_version": "3", "opaque_ids": [], "held": {}}'),
    ("titles", b'{"title_version": 3}'),
    ("rekey", b'{"half'),
    ("rekey", b'{"title_version": 3, "opaque_ids": [], "held": {}}'),
])
def test_a_file_of_another_shape_is_named(path, name, content):
    path.with_suffix(f".{name}.json").write_bytes(content)
    before = _files(path)
    with pytest.raises(BrokenFileError, match=rf"db\.{name}\.json cannot be read"):
        canonicalize(str(path))
    assert _files(path) == before


def test_an_emptied_database_is_not_imported_as_empty(path):
    good = path.read_bytes()
    path.write_bytes(b"")
    assert m0002._read_entries(path) is None
    path.write_bytes(good)
    assert list(m0002._read_entries(path)) == ["u"]
