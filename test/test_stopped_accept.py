"""An accept that stops between two writes leaves no row unheld and out of quarantine."""
from __future__ import annotations

import pytest
from mediavocab.models.signals import Signals

import media_archivist.canonicalize as canon
from media_archivist import rekey
from media_archivist.index import Index
from media_archivist.models.canonical_record import QuarantineEntry, QuarantineSidecar
from media_archivist.storage import EnvelopeJsonStorage


@pytest.fixture(autouse=True)
def offline(monkeypatch):  # an empty list of providers means all of them
    monkeypatch.setattr(canon, "_select_providers", lambda names: [])


STEPS = {"hold": (rekey, "hold"), "records": (canon, "save_canonical"),
         "quarantine": (canon, "save_quarantine"), "database": (EnvelopeJsonStorage, "store")}


@pytest.mark.parametrize("step", STEPS)
def test_a_stopped_accept(tmp_path, monkeypatch, step):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db["u"] = {"source": "bandcamp", "url": "u", "title": "A", "artist": "B"}
    db.store()
    row = next(iter(Index(path).view())).id
    canon.save_quarantine(path, QuarantineSidecar(entries={row: QuarantineEntry(
        row_id=row, candidate_canonical_id="proposed", proposed_signals=Signals(title="A"))}))

    def stop(*args, **kwargs):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(*STEPS[step], stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.quarantine_resolve(path, row)

    waits = row in canon.load_quarantine(path).entries
    record = canon.load_canonical(path).records.get("proposed")
    held = rekey.held_rows(path).get(row) == "proposed" and record and row in record.members
    assert waits or held

    if waits:  # the second call ends it
        assert canon.quarantine_resolve(path, row)
        assert not canon.load_quarantine(path).entries
    assert rekey.held_rows(path)[row] == "proposed"
    assert canon.load_canonical(path).records["proposed"].members == [row]
    canon.canonicalize(path)
    assert EnvelopeJsonStorage(path)["u"]["_meta"]["canonical_id"] == "proposed"
