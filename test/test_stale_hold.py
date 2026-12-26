"""A row that a run places by its title has no hold from before."""
from __future__ import annotations

from pathlib import Path

import pytest
from mediavocab.models.signals import Signals

import media_archivist.canonicalize as canon
from media_archivist import rekey
from media_archivist.models.canonical_record import QuarantineEntry, QuarantineSidecar
from test_stopped_accept import _records_of, _row, _stop, provider  # noqa: F401

ONE, OTHER = "5b11f4ce-a62d-471e-81fc-a69a8278c7da", "9c9f1380-2516-4fc9-a3e6-f9f61941d090"


def _library(tmp_path):
    """``u`` waits in quarantine; ``v`` has a record of its own."""
    path = str(tmp_path / "db.json")
    row, other = _row(path, "u", "Alpha"), _row(path, "v", "Beta")
    canon.canonicalize(path)
    [target] = _records_of(path, other)
    canon.save_quarantine(path, QuarantineSidecar(entries={row: QuarantineEntry(
        row_id=row, proposed_signals=Signals(title="Alpha"))}))
    canonical = canon.load_canonical(path)
    canonical.records = {cid: record for cid, record in canonical.records.items()
                         if row not in record.members}
    canon.save_canonical(path, canonical)
    return path, row, target


def _moves_by_its_title(path, row, url="u"):
    """The run after a retitle takes the row with it."""
    assert _records_of(path, row)
    assert row not in rekey.held_rows(path)
    before = _records_of(path, row)
    _row(path, url, "Delta")
    canon.canonicalize(path)
    [record] = _records_of(path, row)
    assert [record] != before
    assert canon.load_canonical(path).records[record].signals.title == "Delta"


def test_after_a_stopped_accept_that_is_not_sent_again(tmp_path, monkeypatch, provider):
    path, row, target = _library(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", _stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.quarantine_resolve(path, row, target)
    canon.canonicalize(path)
    assert not canon.load_quarantine(path).entries
    _moves_by_its_title(path, row)


def test_after_a_stopped_run_and_a_silent_provider(tmp_path, monkeypatch, provider):
    path = str(tmp_path / "db.json")
    provider.artist_id = ONE
    _row(path, "a", "Alpha")
    canon.canonicalize(path)
    provider.artist_id = OTHER
    twin = _row(path, "b", "ALPHA")
    canon.canonicalize(path)
    song = _row(path, "c", "Beta")
    canon.canonicalize(path)
    [chosen] = _records_of(path, song)
    assert canon.quarantine_resolve(path, twin, chosen)
    row = _row(path, "x", "alpha")
    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", _stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.canonicalize(path)
    assert rekey.held_rows(path)[row] == chosen
    provider.artist_id = None
    canon.canonicalize(path)
    assert _records_of(path, row) != [chosen]
    _moves_by_its_title(path, row, "x")


def _accepted(tmp_path):
    path, row, target = _library(tmp_path)
    assert canon.quarantine_resolve(path, row, target)
    return path, row, target


def test_after_the_canonical_file_is_deleted(tmp_path, provider):
    path, row, _ = _accepted(tmp_path)
    Path(path).with_suffix(".canonical.json").unlink()
    canon.canonicalize(path)
    _moves_by_its_title(path, row)


def test_after_the_held_record_is_removed_by_hand(tmp_path, provider):
    path, row, target = _accepted(tmp_path)
    canonical = canon.load_canonical(path)
    del canonical.records[target]
    canon.save_canonical(path, canonical)
    canon.canonicalize(path)
    _moves_by_its_title(path, row)


def test_a_stopped_move_keeps_its_hold(tmp_path, monkeypatch, provider):
    path, row, target = _accepted(tmp_path)
    third = _row(path, "w", "Gamma")
    canon.canonicalize(path)
    [chosen] = _records_of(path, third)
    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", _stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.quarantine_resolve(path, row, chosen)
    canon.canonicalize(path)
    assert _records_of(path, row) == [target]
    assert rekey.held_rows(path)[row] == chosen


def test_a_hold_on_a_retired_record_stays(tmp_path, provider):
    path, row, target = _accepted(tmp_path)
    canonical = canon.load_canonical(path)
    record = canonical.records.pop(target)
    record.canonical_id = "new"
    canonical.records["new"] = record
    canon.save_canonical(path, canonical)
    rekey.save_aliases(path, {**rekey.load_aliases(path, canonical.records), target: "new"})
    canon.canonicalize(path)
    assert _records_of(path, row) == ["new"]
    assert row in rekey.held_rows(path)


def test_a_dropped_hold_is_logged_once(tmp_path, provider, caplog):
    path = str(tmp_path / "db.json")
    rows = sorted(_row(path, url, title) for url, title in
                  [("a", "Alpha"), ("b", "Beta"), ("c", "Gamma"), ("d", "Delta")])
    rekey.hold(path, {row: "gone" for row in rows}, linked=True)

    canon.canonicalize(path)

    [message] = [r.getMessage() for r in caplog.records if "hold" in r.getMessage()]
    assert "4 row(s)" in message
    assert "quarantine-resolve --row-id <row> --canonical-id <record>" in message
    assert message.splitlines()[1:] == [f"  row {row} was held for gone" for row in rows]
    caplog.clear()
    canon.canonicalize(path)
    assert not [r for r in caplog.records if "hold" in r.getMessage()]
