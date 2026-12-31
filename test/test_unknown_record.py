"""An accept names a record that is there, or the proposal of the row."""
from __future__ import annotations

import pytest
from mediavocab.models.signals import Signals

from media_archivist.canonicalize import (UnknownRecordError, load_canonical, load_quarantine,
                                          quarantine_resolve, save_quarantine)
from media_archivist.cli import main
from media_archivist.index import Index
from media_archivist.models.canonical_record import QuarantineEntry, QuarantineSidecar
from media_archivist.storage import EnvelopeJsonStorage


@pytest.fixture
def waiting(tmp_path):
    """A database with one row in quarantine, proposed for a record that is not made yet."""
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db["u"] = {"source": "bandcamp", "url": "u", "title": "A", "artist": "B"}
    db.store()
    row = next(iter(Index(path).view())).id
    save_quarantine(path, QuarantineSidecar(entries={row: QuarantineEntry(
        row_id=row, candidate_canonical_id="proposed", proposed_signals=Signals(title="A"))}))
    return path, row


def _state(path):
    return sorted(load_canonical(path).records), sorted(load_quarantine(path).entries)


def test_an_unknown_record_is_refused_and_the_row_waits(waiting):
    path, row = waiting
    before = _state(path)
    with pytest.raises(UnknownRecordError, match="no record has the id none"):
        quarantine_resolve(path, row, canonical_id="none")
    assert _state(path) == before == ([], [row])


@pytest.mark.parametrize("named", [None, "proposed"])
def test_the_proposal_is_accepted(waiting, named):
    path, row = waiting
    assert quarantine_resolve(path, row, canonical_id=named)
    assert _state(path) == (["proposed"], [])


def test_an_existing_record_is_accepted(waiting):
    path, row = waiting
    quarantine_resolve(path, row)
    save_quarantine(path, QuarantineSidecar(entries={row: QuarantineEntry(row_id=row)}))
    assert quarantine_resolve(path, row, canonical_id="proposed")


def test_the_command_says_which_record_is_unknown(waiting, capsys):
    path, row = waiting
    assert main(["quarantine-resolve", "--db-file", path, "--row-id", row,
                 "--canonical-id", "none"]) == 1
    assert "no record has the id none" in capsys.readouterr().err
    assert _state(path) == ([], [row])


def test_the_server_answers_404(waiting):
    testclient = pytest.importorskip("fastapi.testclient")
    from media_archivist.server.app import create_app

    path, row = waiting
    reply = testclient.TestClient(create_app(path)).post(
        f"/quarantine/{row}/accept", params={"canonical_id": "none"})
    assert reply.status_code == 404 and "no record has the id none" in reply.text
    assert _state(path) == ([], [row])
