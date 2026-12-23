# SPDX-License-Identifier: Apache-2.0
"""A rejected row is only in the record of the reject, also after later runs."""
from __future__ import annotations

import importlib

import pytest
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register

from media_archivist.models.canonical import stable_id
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
