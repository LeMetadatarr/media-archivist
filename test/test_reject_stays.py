# SPDX-License-Identifier: Apache-2.0
"""A rejected row is only in the record of the reject, also after later runs."""
from __future__ import annotations

import importlib
import json

import pytest
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register

from media_archivist.cli import main
from media_archivist.models.canonical import stable_id
from media_archivist.models.canonical_record import QuarantineEntry
from media_archivist.models.raw import Source
from media_archivist.storage import EnvelopeJsonStorage

canon = importlib.import_module("media_archivist.canonicalize")

URL = "https://a.bandcamp.com/track/one"
ROW = stable_id(Source.BANDCAMP, URL)


class _Provider(MetadataProvider):
    name = "stub"
    media: set = set()
    conflict = False

    def is_available(self):
        return True

    def lookup(self, signals):
        if not self.conflict:
            return None
        return ProviderMatch(provider=self.name, confidence=1.0,
                             signals=Signals(title="Something Else", artist="A"))


@pytest.fixture
def provider():
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    register(_Provider())
    yield _Provider
    _Provider.conflict = False
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _state(path):
    records = canon.load_canonical(path).records
    return ([cid for cid, rec in records.items() if ROW in rec.members],
            ROW in canon.load_quarantine(path).entries,
            (EnvelopeJsonStorage(path)[URL].get("_meta") or {}).get("canonical_id"))


@pytest.mark.parametrize("answer", [False, True])
def test_a_rejected_row_stays_rejected(tmp_path, provider, answer):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db[URL] = {"source": "bandcamp", "url": URL, "title": "Tenet", "artist": "A", "duration": 100}
    db.store()
    canon.canonicalize(path)  # the row gets a record
    provider.conflict = True
    canon.canonicalize(path)  # and is quarantined later
    assert canon.quarantine_reject(path, ROW)

    (only,), quarantined, stamp = _state(path)
    assert not quarantined and stamp == only

    provider.conflict = answer
    canon.canonicalize(path)
    assert _state(path) == ([only], False, only)


OTHER = "https://a.bandcamp.com/track/two"
OTHER_ROW = stable_id(Source.BANDCAMP, OTHER)


def _linked_by_a_person(tmp_path, provider):
    """ROW is quarantined, and a person links it to the record of OTHER_ROW."""
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db[OTHER] = {"source": "bandcamp", "url": OTHER, "title": "Dunkirk", "artist": "A", "duration": 100}
    db.store()
    canon.canonicalize(path)
    (record,) = canon.load_canonical(path).records
    db = EnvelopeJsonStorage(path)
    db[URL] = {"source": "bandcamp", "url": URL, "title": "Tenet", "artist": "A", "duration": 100}
    db.store()
    provider.conflict = True
    canon.canonicalize(path)
    assert ROW in canon.load_quarantine(path).entries
    assert main(["quarantine-resolve", "--db-file", path, "--row-id", ROW,
                 "--canonical-id", record]) == 0
    return path, record


def _quarantine_again(path, candidate):
    sidecar = canon.load_quarantine(path)
    sidecar.entries[ROW] = QuarantineEntry(row_id=ROW, candidate_canonical_id=candidate,
                                           proposed_signals=Signals(title="Tenet", artist="A"))
    canon.save_quarantine(path, sidecar)


def test_a_link_of_a_person_stays(tmp_path, provider):
    path, record = _linked_by_a_person(tmp_path, provider)

    canon.canonicalize(path)
    assert _state(path) == ([record], False, record)

    _quarantine_again(path, "another-proposal")  # as an older release does
    assert main(["quarantine-reject", "--db-file", path, "--row-id", ROW]) == 0
    assert _state(path) == ([record], False, record)


def test_a_reject_of_the_linked_record_wins(tmp_path, provider, capsys):
    path, record = _linked_by_a_person(tmp_path, provider)
    _quarantine_again(path, record)

    assert main(["quarantine-reject", "--db-file", path, "--row-id", ROW]) == 0

    (only,), quarantined, stamp = _state(path)
    assert only != record and stamp == only and not quarantined
    assert record in capsys.readouterr().err


def test_a_reject_names_the_record_and_the_row_can_go_back(tmp_path, provider, capsys, caplog):
    path, record = _linked_by_a_person(tmp_path, provider)
    marker = json.loads((tmp_path / "db.titles.json").read_text())
    del marker["linked"]  # a link from an older release
    (tmp_path / "db.titles.json").write_text(json.dumps(marker))
    db = EnvelopeJsonStorage(path)
    del db[OTHER]  # ROW is the one member that stays
    db.store()
    sidecar = canon.load_canonical(path)
    sidecar.records[record].members = [ROW]
    canon.save_canonical(path, sidecar)
    _quarantine_again(path, "another-proposal")

    assert main(["quarantine-reject", "--db-file", path, "--row-id", ROW]) == 0

    assert record in capsys.readouterr().err
    assert any(ROW in r.getMessage() and record in r.getMessage() for r in caplog.records)
    records = canon.load_canonical(path)
    assert records.records[record].members == []  # kept: other files can name it
    assert records.count() == 1

    assert main(["quarantine-resolve", "--db-file", path, "--row-id", ROW,
                 "--canonical-id", record]) == 0
    assert _state(path) == ([record], False, record)


def test_a_row_that_is_not_in_quarantine_needs_a_record_to_go_to(tmp_path, provider):
    path, record = _linked_by_a_person(tmp_path, provider)

    assert main(["quarantine-resolve", "--db-file", path, "--row-id", ROW]) == 1
    assert main(["quarantine-resolve", "--db-file", path, "--row-id", ROW,
                 "--canonical-id", "no-such-record"]) == 1
    assert main(["quarantine-resolve", "--db-file", path, "--row-id", "no-such-row",
                 "--canonical-id", record]) == 1
    assert _state(path) == ([record], False, record)


def test_the_web_routes_mark_a_link_and_name_what_a_bulk_reject_leaves(tmp_path, provider):
    pytest.importorskip("fastapi")
    pytest.importorskip("jinja2")
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    path, record = _linked_by_a_person(tmp_path, provider)
    with TestClient(create_app(path)) as client:
        _quarantine_again(path, record)
        client.post(f"/ui/quarantine/{ROW}/accept")
        canon.canonicalize(path)
        assert _state(path) == ([record], False, record)

        _quarantine_again(path, record)
        page = client.post("/ui/quarantine/bulk/reject", data={"row_ids": [ROW]}).text
    assert "Rejected 1" in page
    assert "1 row left a record" in page
    assert f"{ROW} left {record}" in page
