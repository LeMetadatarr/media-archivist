"""A record is not joined to an answer that names another work or artist."""
from __future__ import annotations

import pytest
from mediavocab import MediaType
from mediavocab.models import ExternalIds
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register
from metadatarr.resolve.entities import EntityRole, EntitySidecar, ProviderEntity

from media_archivist.canonicalize import (canonicalize, load_canonical, quarantine_reject,
                                          quarantine_resolve)
from media_archivist.entities import load_entities, upsert_entity
from media_archivist.storage import EnvelopeJsonStorage

ONE = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
OTHER = "9c9f1380-2516-4fc9-a3e6-f9f61941d090"


class _Answers(MetadataProvider):
    """Answers each row with the ids that the test set for its title."""
    name = "answers"
    media = {MediaType.MUSIC}
    ids: dict = {}

    def is_available(self) -> bool:
        return True

    def lookup(self, signals: Signals) -> ProviderMatch:
        ids = ExternalIds(**self.ids[signals.title])
        return ProviderMatch(
            provider=self.name, confidence=0.9, external_ids=ids,
            signals=Signals(title=signals.title, artist=signals.artist, medium=MediaType.MUSIC),
            relations={EntityRole.ARTIST: [ProviderEntity(
                role=EntityRole.ARTIST, name=signals.artist, external_ids=ids)]})


# two spellings of one title: one fingerprint, and the provider can tell the rows apart
TITLES = {"a": "Lithium", "b": "LITHIUM"}


@pytest.fixture
def add(tmp_path):
    """Add one row of one song, whose provider answers *ids*, and canonicalize."""
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    register(_Answers())
    _Answers.ids = {}
    path = str(tmp_path / "library.json")

    def add(url, **ids):
        db = EnvelopeJsonStorage(path)
        db[url] = {**db.get(url, {}), "source": "bandcamp", "url": url, "title": TITLES[url],
                   "artist": "Nirvana"}
        db.store()
        _Answers.ids[TITLES[url]] = ids
        return canonicalize(path, providers=["answers"])

    add.path = path
    yield add
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _facts(canonical):
    return [(r.canonical_id, r.members, r.signals, r.external_ids) for r in canonical.records.values()]


def test_a_stored_record_keeps_out_another_artist(add):
    stored = _facts(add("a", musicbrainz_artist=ONE)[0])

    for _ in range(2):  # a second run adds nothing
        canonical, quarantine, entities = add("b", musicbrainz_artist=OTHER)
        assert _facts(canonical) == stored
        [waiting] = quarantine.entries.values()
        assert waiting.candidate_canonical_id == stored[0][0]
        assert [(c.signal, c.ours, c.theirs) for c in waiting.conflicts] == [
            ("external_ids[musicbrainz_artist]", ONE, OTHER)]
        assert len(entities.entities) == 1


def test_a_row_that_a_record_holds_stays_in_it(add):
    """A source that gives an artist a new id, or a join of an older release."""
    add("a", musicbrainz_artist=ONE)
    add("b", musicbrainz_artist=ONE)
    for _ in range(2):
        canonical, quarantine, entities = add("b", musicbrainz_artist=OTHER)
        [record] = canonical.records.values()
        assert len(record.members) == 2
        assert record.external_ids.musicbrainz_artist == ONE
        assert not quarantine.entries
        assert len(record.relations["artist"]) == len(entities.entities) == 2


@pytest.mark.parametrize("first, second", [
    ({"musicbrainz_artist": ONE}, {"musicbrainz_artist": f" {ONE.upper()} "}),
    ({"imdb": "tt0133093"}, {"imdb": "TT0133093"}),
    ({"musicbrainz_release": ONE}, {"musicbrainz_release": OTHER}),
    ({"isbn_13": "9780261102217"}, {"isbn_13": "9780547928227"}),
    ({"musicbrainz_artist": ONE}, {"wikidata": "Q11649"}),
], ids=["spelling", "imdb case", "two releases", "two editions", "another kind"])
def test_a_stored_record_takes_the_same_work(add, first, second):
    add("a", **first)
    canonical, quarantine, entities = add("b", **second)
    assert [len(r.members) for r in canonical.records.values()] == [2]
    assert not quarantine.entries
    assert len(entities.entities) == 1


@pytest.mark.parametrize("decide", [quarantine_resolve, quarantine_reject])
def test_a_person_decides_about_the_row(add, decide):
    add("a", musicbrainz_artist=ONE)
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert decide(add.path, row_id)
    canonical, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    assert not quarantine.entries
    assert sorted(len(r.members) for r in canonical.records.values()) == (
        [2] if decide is quarantine_resolve else [1, 1])
    assert load_canonical(add.path).records.keys() == canonical.records.keys()


def _artist(**ids):
    return ProviderEntity(role=EntityRole.ARTIST, name="Nirvana", external_ids=ExternalIds(**ids))


def test_two_artists_of_one_name_stay_two():
    sidecar = EntitySidecar()
    first = upsert_entity(sidecar, _artist(musicbrainz_artist=ONE))
    second = upsert_entity(sidecar, _artist(musicbrainz_artist=OTHER))
    assert first != second
    assert upsert_entity(sidecar, _artist(musicbrainz_artist=OTHER)) == second
    assert upsert_entity(sidecar, _artist(musicbrainz_artist=ONE.upper())) == first
    assert [r.external_ids.musicbrainz_artist for r in sidecar.entities.values()] == [ONE, OTHER]
