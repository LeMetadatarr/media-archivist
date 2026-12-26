"""An accept that stops between two writes leaves no row unheld and out of quarantine."""
from __future__ import annotations

import pytest
from mediavocab.models import ExternalIds
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import MetadataProvider, ProviderMatch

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


class _Provider(MetadataProvider):
    """Adds nothing, or answers another year, which puts the row in question."""
    name = "stub"
    media: set = set()
    year = None
    artist_id = None

    def is_available(self):
        return True

    def lookup(self, signals):
        ids = ExternalIds(musicbrainz_artist=self.artist_id) if self.artist_id else ExternalIds()
        return ProviderMatch(provider=self.name, confidence=1.0, external_ids=ids,
                             signals=signals.model_copy(update={"year": self.year or signals.year}))


@pytest.fixture
def provider(monkeypatch):
    stub = _Provider()
    monkeypatch.setattr(canon, "_select_providers", lambda names: [stub])
    return stub


def _row(path, url, title, year=None):
    db = EnvelopeJsonStorage(path)
    db[url] = {**db.get(url, {}), "source": "youtube_music", "url": url, "title": title, "artist": "B",
               **({"year": year} if year else {})}
    db.store()
    return {e.url: e.id for e in Index(path).view()}[url]


def _records_of(path, row):
    return [cid for cid, record in canon.load_canonical(path).records.items()
            if row in record.members]


def _stop(*args, **kwargs):
    raise RuntimeError("stopped")


@pytest.mark.parametrize("disagrees", [False, True], ids=["agrees", "disagrees"])
@pytest.mark.parametrize("before", ["nothing", "moved", "rejected"])
def test_a_stopped_move_leaves_the_row_where_it_was(tmp_path, monkeypatch, provider, before,
                                                    disagrees):
    path = str(tmp_path / "db.json")
    row = _row(path, "u", "Alpha", 1990)
    others = [_row(path, "v", "Beta"), _row(path, "w", "Gamma")]
    canon.canonicalize(path)
    [first], [second] = (_records_of(path, other) for other in others)
    if before == "moved":
        assert canon.quarantine_resolve(path, row, first)
    elif before == "rejected":
        canon.save_quarantine(path, QuarantineSidecar(entries={row: QuarantineEntry(
            row_id=row, proposed_signals=Signals(title="Alpha"))}))
        assert canon.quarantine_reject(path, row)
    [old] = _records_of(path, row)

    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", _stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.quarantine_resolve(path, row, second)
    provider.year = 1970 if disagrees else None
    canon.canonicalize(path)

    assert _records_of(path, row) == [old]
    assert row not in canon.load_quarantine(path).entries
    assert canon.quarantine_resolve(path, row, second)
    canon.canonicalize(path)
    assert _records_of(path, row) == [second]


@pytest.mark.parametrize("had_a_record", [False, True], ids=["new row", "row with a record"])
def test_a_stopped_run_still_moves_a_row_that_follows_a_decision(tmp_path, monkeypatch, provider,
                                                                 had_a_record):
    """``x`` takes the title and the id that a person decided about for its twin."""
    path = str(tmp_path / "db.json")
    one, other = "5b11f4ce-a62d-471e-81fc-a69a8278c7da", "9c9f1380-2516-4fc9-a3e6-f9f61941d090"
    provider.artist_id = one
    _row(path, "a", "Alpha")
    canon.canonicalize(path)
    provider.artist_id = other
    twin = _row(path, "b", "ALPHA")
    canon.canonicalize(path)
    assert canon.quarantine_resolve(path, twin)
    [target] = _records_of(path, twin)
    if had_a_record:
        provider.artist_id = None
        _row(path, "x", "Gamma")
        canon.canonicalize(path)

    provider.artist_id = other
    row = _row(path, "x", "alpha")
    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_canonical", _stop)
        with pytest.raises(RuntimeError, match="stopped"):
            canon.canonicalize(path)
    canon.canonicalize(path)

    assert _records_of(path, row) == [target]
    assert rekey.held_rows(path)[row] == target
