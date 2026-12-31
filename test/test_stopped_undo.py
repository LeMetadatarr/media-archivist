"""A move that takes a decision back still takes it back when it stops and is sent again."""
from __future__ import annotations

import pytest

import media_archivist.canonicalize as canon
from media_archivist import rekey
from media_archivist.storage import EnvelopeJsonStorage
from test_stopped_accept import _records_of, _row, provider  # noqa: F401

ONE, OTHER = "5b11f4ce-a62d-471e-81fc-a69a8278c7da", "9c9f1380-2516-4fc9-a3e6-f9f61941d090"
WRITES = [(rekey, "note_opaque"), (rekey, "save_aliases"), (rekey, "hold"),
          (canon, "save_canonical"), (canon, "save_quarantine"), (EnvelopeJsonStorage, "store")]


def _stop_at(patch, number):
    """Raise in place of the write with this number."""
    count = iter(range(number + 100))

    def wrap(real):
        def write(*args, **kwargs):
            if next(count) == number:
                raise RuntimeError("stopped")
            return real(*args, **kwargs)
        return write

    for owner, name in WRITES:
        patch.setattr(owner, name, wrap(getattr(owner, name)))


@pytest.mark.parametrize("number", range(8))
@pytest.mark.parametrize("decide", [canon.quarantine_resolve, canon.quarantine_reject],
                         ids=["accept", "reject"])
def test_a_stopped_move_still_takes_the_decision_back(tmp_path, monkeypatch, provider, decide,
                                                      number):
    path = str(tmp_path / "db.json")
    provider.artist_id = ONE
    _row(path, "a", "Alpha")
    canon.canonicalize(path)
    provider.artist_id = OTHER
    row = _row(path, "b", "ALPHA")
    canon.canonicalize(path)
    assert decide(path, row)
    song = _row(path, "c", "Beta")
    canon.canonicalize(path)
    [chosen] = _records_of(path, song)

    with monkeypatch.context() as patch:
        _stop_at(patch, number)
        try:
            canon.quarantine_resolve(path, row, chosen)
        except RuntimeError:
            pass
    assert canon.quarantine_resolve(path, row, chosen)

    later = _row(path, "d", "alpha")
    canon.canonicalize(path)
    assert later in canon.load_quarantine(path).entries
    assert not _records_of(path, later)
