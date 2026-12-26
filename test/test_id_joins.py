"""A record is not joined to an answer that names another work or artist."""
from __future__ import annotations

import pytest
from mediavocab import MediaType
from mediavocab.models import ExternalIds
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register
from metadatarr.resolve.entities import EntityRole, EntitySidecar, ProviderEntity

import media_archivist.canonicalize as canon
from media_archivist.canonicalize import (canonicalize, load_canonical, quarantine_reject,
                                          quarantine_resolve, save_canonical)
from media_archivist.entities import load_entities, upsert_entity
from media_archivist.index import Index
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

    def lookup(self, signals: Signals):
        if self.ids[signals.title] is None:  # silent: a timeout, or nothing found
            return None
        ids = ExternalIds(**self.ids[signals.title])
        return ProviderMatch(
            provider=self.name, confidence=0.9, external_ids=ids,
            signals=Signals(**{"title": signals.title, "artist": signals.artist,
                               "medium": MediaType.MUSIC, **self.signals}),
            relations={EntityRole.ARTIST: [ProviderEntity(
                role=EntityRole.ARTIST, name=signals.artist, external_ids=ids)]})


# two spellings of one title: one fingerprint, and the provider can tell the rows apart
TITLES = {"a": "Lithium", "b": "LITHIUM", "c": "LiThIuM", "d": "LITHIum", "e": "lithiuM"}


@pytest.fixture
def add(tmp_path):
    """Add one row of one song, whose provider answers *ids*, and canonicalize."""
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    register(_Answers())
    _Answers.ids = {}
    _Answers.signals = {}
    path = str(tmp_path / "library.json")

    def add(url, title=None, silent=False, duration=None, medium=None, **ids):
        db = EnvelopeJsonStorage(path)
        title = title or TITLES[url]
        db[url] = {**db.get(url, {}), "source": "bandcamp", "url": url, "title": title,
                   "artist": "Nirvana", **({"duration": duration} if duration else {}),
                   **({"_meta": {"medium": medium}} if medium else {})}
        db.store()
        _Answers.ids[title] = None if silent else ids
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
    ({"musicbrainz_release_group": ONE}, {"musicbrainz_release_group": OTHER}),
    ({"imdb": "tt0133093"}, {"imdb": "n/a"}),
    ({"tmdb_movie": 603}, {"tmdb_movie": 0}),
], ids=["spelling", "imdb case", "two releases", "two editions", "another kind",
        "two release groups", "placeholder text", "placeholder zero"])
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


def test_a_placeholder_does_not_take_the_place_of_an_id(add):
    add("a", imdb="n/a")
    canonical, quarantine, _ = add("b", imdb="tt0133093")
    [record] = canonical.records.values()
    assert record.external_ids.imdb == "tt0133093"
    assert not quarantine.entries


ASKED = {"musicbrainz_artist": OTHER, "wikidata": "Q2"}
STORED = {"musicbrainz_artist": ONE, "wikidata": "Q1"}


def _ask(add):
    add("a", **STORED)
    _, quarantine, _ = add("b", **ASKED)
    [waiting] = quarantine.entries.values()
    return waiting


@pytest.mark.parametrize("answer", [
    {"silent": True}, {}, {"imdb": "tt0133093"}, {"musicbrainz_artist": "n/a"},
    {"silent": True, "duration": 257},
], ids=["silent", "no id", "another kind only", "placeholder", "a duration is learned"])
def test_the_question_stays_until_an_id_answers_it(add, answer):
    waiting = _ask(add)
    for _ in range(2):
        canonical, quarantine, _ = add("b", **answer)
        assert [len(r.members) for r in canonical.records.values()] == [1]
        assert list(quarantine.entries.values()) == [waiting]


@pytest.mark.parametrize("answer", [
    STORED, {"wikidata": "Q1"},
], ids=["both", "one of the two"])
def test_an_id_equal_to_the_record_answers_the_question(add, answer):
    _ask(add)
    canonical, quarantine, _ = add("b", **answer)
    assert [len(r.members) for r in canonical.records.values()] == [2]
    assert not quarantine.entries


def test_one_of_two_kinds_given_again_is_asked_again(add):
    _ask(add)
    canonical, quarantine, _ = add("b", wikidata="Q2")
    [waiting] = quarantine.entries.values()
    assert [c.signal for c in waiting.conflicts] == ["external_ids[wikidata]"]
    assert [len(r.members) for r in canonical.records.values()] == [1]


def test_a_new_title_ends_the_question(add):
    _ask(add)
    canonical, quarantine, _ = add("b", title="Polly", silent=True)
    assert not quarantine.entries
    assert [len(r.members) for r in canonical.records.values()] == [1, 1]


def _record_of(path, canonical, url):
    [row_id] = [e.id for e in Index(path).view() if e.url == url]
    [record] = [r for r in canonical.records.values() if row_id in r.members]
    return record.canonical_id


@pytest.mark.parametrize("decide, with_a", [(quarantine_resolve, True), (quarantine_reject, False)],
                         ids=["accepted", "rejected"])
def test_a_decision_holds_for_later_rows_with_that_id(add, decide, with_a):
    add("a", musicbrainz_artist=ONE)
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert decide(add.path, row_id)
    for url in ("c", "d"):
        canonical, quarantine, _ = add(url, musicbrainz_artist=OTHER)
        assert not quarantine.entries
        assert _record_of(add.path, canonical, url) == _record_of(add.path, canonical, "b")
        assert (_record_of(add.path, canonical, url) == _record_of(add.path, canonical, "a")) is with_a
    canonical, quarantine, _ = add("d", musicbrainz_artist=OTHER)  # one more scan moves no row
    assert not quarantine.entries
    assert len({_record_of(add.path, canonical, url) for url in "bcd"}) == 1


@pytest.mark.parametrize("decide, moved_to_a", [(quarantine_resolve, False),
                                                (quarantine_reject, True)],
                         ids=["a wrong accept", "a wrong reject"])
def test_a_move_takes_the_decision_back(add, decide, moved_to_a):
    canonical, _, _ = add("a", musicbrainz_artist=ONE)
    home = _record_of(add.path, canonical, "a")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert decide(add.path, row_id)
    canonical, _, _ = add("c", musicbrainz_artist=OTHER)
    target = home
    if not moved_to_a:  # out of "a", into a record of another song
        canonical, _, _ = add("x", title="Breed", musicbrainz_artist=OTHER)
        target = _record_of(add.path, canonical, "x")
    ids = {e.url: e.id for e in Index(add.path).view()}
    for url in "bc":
        assert quarantine_resolve(add.path, ids[url], target)
    for _ in range(2):
        canonical, quarantine, _ = add("d", musicbrainz_artist=OTHER)
        assert len(quarantine.entries) == 1
    assert {_record_of(add.path, canonical, url) for url in "bc"} == {target}


def _silent_scans(add, url):
    canonical, quarantine, _ = add(url, silent=True)
    home = _record_of(add.path, canonical, url)
    for _ in range(2):
        canonical, quarantine, _ = add(url, silent=True)
        assert not quarantine.entries
        assert _record_of(add.path, canonical, url) == home
    return home


def test_a_silent_provider_leaves_a_rejected_row_where_it_is(add):
    add("a", silent=True)
    _Answers.signals = {"year": 1991}
    add("a", musicbrainz_artist=ONE)
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_reject(add.path, row_id)
    canonical, _, _ = add("c", musicbrainz_artist=OTHER)
    home = _record_of(add.path, canonical, "c")
    assert _silent_scans(add, "c") == home


def test_a_silent_provider_leaves_a_row_in_a_record_of_another_name(add):
    add("a", musicbrainz_artist=ONE)
    canonical, _, _ = add("x", title="Litio", musicbrainz_artist=OTHER)
    litio = _record_of(add.path, canonical, "x")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id, litio)
    canonical, _, _ = add("c", musicbrainz_artist=OTHER)
    assert _record_of(add.path, canonical, "c") == litio
    assert _silent_scans(add, "c") == litio


def test_a_second_id_of_the_chosen_record_asks_once(add):
    add("a", musicbrainz_artist=ONE)
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_reject(add.path, row_id)
    canonical, _, _ = add("c", musicbrainz_artist=OTHER, wikidata="Q2")
    chosen = _record_of(add.path, canonical, "c")
    for _ in range(3):
        canonical, quarantine, _ = add("d", musicbrainz_artist=OTHER, wikidata="Q3")
        [waiting] = quarantine.entries.values()
        assert waiting.candidate_canonical_id == chosen
        assert [(c.signal, c.ours, c.theirs) for c in waiting.conflicts] == [
            ("external_ids[wikidata]", "Q2", "Q3")]
    assert quarantine_resolve(add.path, waiting.row_id)
    for _ in range(3):
        canonical, quarantine, _ = add("e", musicbrainz_artist=OTHER, wikidata="Q3")
        assert not quarantine.entries
        assert _record_of(add.path, canonical, "e") == chosen
    assert _silent_scans(add, "e") == chosen


def test_a_silent_provider_follows_two_decisions(add):
    add("a", musicbrainz_artist=ONE)
    canonical, _, _ = add("x", title="Litio", musicbrainz_artist=OTHER)
    litio = _record_of(add.path, canonical, "x")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_reject(add.path, row_id)
    add("c", musicbrainz_artist=OTHER, wikidata="Q2")
    _, quarantine, _ = add("d", musicbrainz_artist=OTHER, wikidata="Q3")
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id, litio)
    canonical, _, _ = add("e", musicbrainz_artist=OTHER, wikidata="Q3")
    assert _record_of(add.path, canonical, "e") == litio
    assert _silent_scans(add, "e") == litio


def test_each_reject_gives_its_own_record(add):
    add("a", musicbrainz_artist=ONE)
    add("b", musicbrainz_artist=OTHER)
    _, quarantine, _ = add("c", musicbrainz_artist=OTHER)
    for row_id in list(quarantine.entries):
        assert quarantine_reject(add.path, row_id)
    canonical, _, _ = add("a", musicbrainz_artist=ONE)
    assert len(canonical.records) == 3


def test_a_followed_row_stays_when_its_record_learns_more(add):
    add("a", musicbrainz_artist=ONE)
    canonical, _, _ = add("x", title="Litio", musicbrainz_artist=OTHER)
    litio = _record_of(add.path, canonical, "x")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id, litio)
    add("c", musicbrainz_artist=OTHER)
    add("a", musicbrainz_artist=ONE, wikidata="Q1")  # "a" learns a further id
    for _ in range(3):
        canonical, quarantine, _ = add("c", musicbrainz_artist=OTHER, wikidata="Q2")
        assert not quarantine.entries
        assert _record_of(add.path, canonical, "c") == litio


def test_a_followed_row_is_not_asked_about_after_the_first_row_moves(add):
    add("a", musicbrainz_artist=ONE)
    canonical, _, _ = add("x", title="Litio", musicbrainz_artist=OTHER)
    litio = _record_of(add.path, canonical, "x")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id, litio)
    add("c", musicbrainz_artist=OTHER)
    canonical, _, _ = add("y", title="Breed", musicbrainz_artist=OTHER)
    assert quarantine_resolve(add.path, row_id, _record_of(add.path, canonical, "y"))
    for _ in range(3):
        canonical, quarantine, _ = add("c", musicbrainz_artist=OTHER)
        assert not quarantine.entries
        assert _record_of(add.path, canonical, "c") == litio


def test_a_followed_row_is_held_when_the_run_stops_after_the_records(add, monkeypatch):
    add("a", musicbrainz_artist=ONE)
    canonical, _, _ = add("x", title="Litio", musicbrainz_artist=OTHER)
    litio = _record_of(add.path, canonical, "x")
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id, litio)

    def stop(*_):
        raise OSError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(canon, "save_quarantine", stop)
        with pytest.raises(OSError):
            add("c", musicbrainz_artist=OTHER)
    assert _silent_scans(add, "c") == litio


def test_a_decision_covers_its_own_id_only(add):
    add("a", musicbrainz_artist=ONE)
    _, quarantine, _ = add("b", musicbrainz_artist=OTHER)
    [row_id] = quarantine.entries
    assert quarantine_resolve(add.path, row_id)
    _, quarantine, _ = add("c", musicbrainz_artist="0" * 36)
    assert len(quarantine.entries) == 1


@pytest.mark.parametrize("disagreement", ["a provider with the row", "two providers"])
def test_a_question_about_an_id_is_not_replaced(add, monkeypatch, disagreement):
    waiting = _ask(add)
    if disagreement == "two providers":
        monkeypatch.setattr(canon, "_consolidate", lambda matches, local: (None, ExternalIds(), []))
    else:
        _Answers.signals = {"medium": MediaType.MOVIE}
    _, quarantine, _ = add("b", **ASKED)
    assert quarantine.entries[waiting.row_id] == waiting
    assert EnvelopeJsonStorage(add.path)["b"]["_meta"]["canonical_status"] == "quarantined"


def test_a_row_that_waits_has_its_status_after_an_import(add):
    _ask(add)
    db = EnvelopeJsonStorage(add.path)
    db["b"] = {k: v for k, v in db["b"].items() if k != "_meta"}
    db.store()
    add("b", silent=True)
    assert EnvelopeJsonStorage(add.path)["b"]["_meta"]["canonical_status"] == "quarantined"


def test_a_new_medium_ends_the_question(add):
    waiting = _ask(add)
    _, quarantine, _ = add("b", medium="movie", silent=True)
    assert waiting.row_id not in quarantine.entries


def test_a_record_stored_with_a_placeholder_takes_one_id(add):
    canonical, _, _ = add("a")
    [record] = canonical.records.values()
    record.external_ids.imdb = "n/a"  # as an older release stored it
    save_canonical(add.path, canonical)
    add("b", imdb="tt0000001")
    canonical, quarantine, _ = add("c", imdb="tt0000002")
    assert [r.external_ids.imdb for r in canonical.records.values()] == ["tt0000001"]
    assert len(quarantine.entries) == 1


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
