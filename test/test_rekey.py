# SPDX-License-Identifier: Apache-2.0
"""A new title version moves the stored IDs; offline, with stand-ins for both versions."""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import sys
import threading
from pathlib import Path

import mediavocab.text
import pytest
from mediavocab import ContentForm
from mediavocab.models import ExternalIds
from mediavocab.models.signals import SignalConflict, Signals, signal_hash
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register
from metadatarr.resolve.entities import EntityRole, ProviderEntity

from media_archivist import _atomic
from media_archivist import rekey as rekey_module
from media_archivist.canonicalize import (
    canonicalize,
    load_canonical,
    load_quarantine,
    quarantine_reject,
    quarantine_resolve,
    save_canonical,
    save_quarantine,
)
from media_archivist.cli import main
from media_archivist.entities import load_entities
from media_archivist.models.canonical import stable_id
from media_archivist.models.canonical_record import QuarantineEntry
from media_archivist.models.raw import Source
from media_archivist.storage import EnvelopeJsonStorage

# the module, not the function of the same name in the package
canonicalize_module = importlib.import_module("media_archivist.canonicalize")

# version 1 cuts a title at "ft" or "feat" inside a word, version 2 does not
_FEAT = {1: re.compile(r"[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]?"),
         2: re.compile(r"(?<!\w)[\(\[]?\s*\b(?:feat|ft|featuring)\b\.?\s+[^\)\]]*[\)\]]?")}


@pytest.fixture
def version(monkeypatch):
    """``signal_hash`` and the title version of one mediavocab release, whole, so
    that the installed release does not count."""
    def use(number):
        def title(text):
            text = _FEAT[number].sub(" ", (text or "").lower())
            return " ".join(re.sub(r"[^\w\s]", " ", text).split())

        def stand_in(s):
            language = (s.language or "").lower()
            if number == 2 and language in ("eng", "english"):
                language = "en"
            country, edition = (s.country or "").upper(), (s.edition or "").lower()
            if number == 2:
                country = "US" if country in ("USA", "UNITED STATES") else country
                edition = " ".join(edition.split())
            parts = [title(s.title), title(s.artist),
                     str(s.year) if s.year is not None else "", country,
                     f"{round(s.runtime):d}" if s.runtime is not None else "",
                     s.medium.value if s.medium else "", language,
                     f"S{s.season}" if s.season is not None else "",
                     f"E{s.episode}" if s.episode is not None else "",
                     s.variant_kind.value if s.variant_kind else "",
                     edition, (s.region or "").upper(),
                     (s.source_format or "").lower(), (s.fanedit_subtype or "").lower()]
            if number == 2 and s.content_form not in (None, ContentForm.PRIMARY):
                parts.append(s.content_form.value)
            return hashlib.sha1("|".join(parts).encode()).hexdigest()

        for module in (sys.modules[__name__], canonicalize_module, rekey_module):
            monkeypatch.setattr(module, "signal_hash", stand_in)
        monkeypatch.setattr(mediavocab.text, "NORMALISE_TITLE_VERSION", number, raising=False)

    use(1)
    return use


class _Label(MetadataProvider):
    """Knows one title: gives it an external id and a label."""
    name = "label-stub"
    media: set = set()

    def is_available(self):
        return True

    def lookup(self, signals):
        if signals.title != "Gift Shop":
            return None
        return ProviderMatch(
            provider=self.name, confidence=1.0, signals=signals,
            external_ids=ExternalIds(musicbrainz_recording="r1"),
            relations={EntityRole.LABEL: [ProviderEntity(name="Acme", role=EntityRole.LABEL)]})


@pytest.fixture(autouse=True)
def providers():
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    register(_Label())
    yield
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _url(key):
    return f"https://a.bandcamp.com/track/{key}"


def _rid(key):
    return stable_id(Source.BANDCAMP, _url(key))


TITLES = {"behind": "Left Behind", "dead": "Left 4 Dead", "shop": "Gift Shop", "tenet": "Tenet"}


def _db(tmp_path, titles=TITLES):
    path = tmp_path / "db.json"
    db = EnvelopeJsonStorage(str(path))
    for key, title in titles.items():
        db[_url(key)] = {"source": "bandcamp", "url": _url(key), "title": title,
                         "artist": "A", "duration": 100}
    db.store()
    return str(path)


def _stamps(path):
    return {key: (row.get("_meta") or {}).get("canonical_id")
            for key, row in ((u.rsplit("/", 1)[-1], r)
                             for u, r in EnvelopeJsonStorage(path).items())}


def _homes(path):
    """row key -> the ids of the records that hold it."""
    records = load_canonical(path).records
    return {key: [cid for cid, rec in records.items() if _rid(key) in rec.members]
            for key in _stamps(path)}


def _state(path):
    """All that a run writes, without the clock."""
    out = {}
    for name in sorted(Path(path).parent.glob("db*.json")):
        text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.+]+", "-", name.read_text())
        out[name.name] = json.loads(text)
    return out


def test_records_move_and_no_row_is_doubled(tmp_path, version, caplog):
    path = _db(tmp_path)
    canonicalize(path)
    assert len(load_canonical(path).records) == 3  # two titles share "le"
    before = {p.name: p.read_text() for p in tmp_path.glob("db*.json")}

    version(2)
    with caplog.at_level(logging.WARNING, logger="media_archivist"):
        canonicalize(path)
        canonicalize(path)

    records = load_canonical(path).records
    assert len(records) == 3
    assert all(len(ids) == 1 for ids in _homes(path).values())
    assert _stamps(path) == {key: ids[0] for key, ids in _homes(path).items()}
    assert _stamps(path)["behind"] == _stamps(path)["dead"]  # no file says who joined them
    assert all(cid == rec.canonical_id == signal_hash(rec.signals)
               for cid, rec in records.items())
    shop = records[_stamps(path)["shop"]]
    assert shop.external_ids.musicbrainz_recording == "r1"
    (label,) = load_entities(path).entities.values()
    assert label.works == [shop.canonical_id]
    assert "records before 3, after 3, changed 2, rows kept with another title 1" in caplog.text
    for name, text in before.items():
        assert (tmp_path / f"{name}.before-title-v2.bak").read_text() == text


def test_a_linked_row_with_a_title_that_version_one_took_for_the_same_stays(tmp_path, version):
    path = _db(tmp_path, {"behind": "Left Behind"})
    canonicalize(path)
    target = _stamps(path)["behind"]
    db = EnvelopeJsonStorage(path)
    db[_url("dead")] = {"source": "bandcamp", "url": _url("dead"), "title": "Left 4 Dead",
                        "artist": "A", "duration": 100}
    db.store()
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("dead")] = QuarantineEntry(row_id=_rid("dead"))
    save_quarantine(path, sidecar)
    quarantine_resolve(path, _rid("dead"), target)

    version(2)
    canonicalize(path)

    assert len(load_canonical(path).records) == 1
    assert _homes(path)["dead"] == _homes(path)["behind"] == [_stamps(path)["dead"]]
    assert _stamps(path)["dead"] == _stamps(path)["behind"] != target


def test_decisions_of_a_person_are_kept(tmp_path, version):
    path = _db(tmp_path, {**TITLES, "waiting": "Swift River", "linked": "Other Name"})
    canonicalize(path)
    sidecar = load_quarantine(path)
    for key in ("behind", "dead", "waiting"):
        title = {**TITLES, "waiting": "Swift River"}[key]
        proposed = Signals(title=title, artist="A", runtime=100, year=1999)
        sidecar.entries[_rid(key)] = QuarantineEntry(
            row_id=_rid(key), candidate_canonical_id=signal_hash(proposed),
            conflicts=[SignalConflict(signal="year", ours="1", theirs="2")],
            proposed_signals=proposed)
    save_quarantine(path, sidecar)
    quarantine_reject(path, _rid("behind"))
    quarantine_resolve(path, _rid("dead"))
    link_target = _stamps(path)["tenet"]
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("linked")] = QuarantineEntry(row_id=_rid("linked"))
    save_quarantine(path, sidecar)
    quarantine_resolve(path, _rid("linked"), link_target)
    rejected = _stamps(path)["behind"]

    version(2)
    from media_archivist.rekey import rekey
    rekey(path)

    records = load_canonical(path).records
    stamps = _stamps(path)
    assert stamps["behind"] == rejected and records[rejected].members == [_rid("behind")]
    accepted = records[stamps["dead"]]
    assert stamps["dead"] == signal_hash(accepted.signals) and accepted.signals.year == 1999
    assert stamps["linked"] == stamps["tenet"]
    assert _rid("linked") in records[stamps["tenet"]].members
    waiting = load_quarantine(path).entries[_rid("waiting")]
    assert waiting.candidate_canonical_id == signal_hash(waiting.proposed_signals)
    assert waiting.conflicts[0].signal == "year"


def test_two_records_that_become_one_are_merged(tmp_path, version):
    path = _db(tmp_path, {"one": "Gift Box", "two": "Gift Box"})
    db = EnvelopeJsonStorage(path)
    row = db.pop(_url("two"))
    db.store()
    canonicalize(path)

    version(2)  # before the next canonicalize, a person accepts the second row
    db = EnvelopeJsonStorage(path)
    db[_url("two")] = row
    db.store()
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("two")] = QuarantineEntry(
        row_id=_rid("two"),
        proposed_signals=load_canonical(path).records[_stamps(path)["one"]].signals)
    save_quarantine(path, sidecar)
    quarantine_resolve(path, _rid("two"))
    assert len(load_canonical(path).records) == 2

    canonicalize(path)
    (record,) = load_canonical(path).records.values()
    assert sorted(record.members) == sorted([_rid("one"), _rid("two")])
    assert set(_stamps(path).values()) == {record.canonical_id}


def _prepare(tmp_path, version):
    tmp_path.mkdir(exist_ok=True)
    version(1)
    path = _db(tmp_path)
    canonicalize(path)
    version(2)
    return path


def test_a_stop_at_any_write_loses_nothing(tmp_path, version, monkeypatch):
    from media_archivist.rekey import rekey
    whole = _prepare(tmp_path / "whole", version)
    real, writes = _atomic.os.replace, []
    monkeypatch.setattr(_atomic.os, "replace", lambda a, b: (writes.append(b), real(a, b)))
    rekey(whole)
    monkeypatch.setattr(_atomic.os, "replace", real)
    expected = _state(whole)
    assert len(writes) > 5

    for stop in range(len(writes)):
        path = _prepare(tmp_path / str(stop), version)
        left = [stop]

        def replace(a, b):
            if not left[0]:
                raise OSError("stopped")
            left[0] -= 1
            real(a, b)

        monkeypatch.setattr(_atomic.os, "replace", replace)
        with pytest.raises(OSError, match="stopped"):
            rekey(path)
        monkeypatch.setattr(_atomic.os, "replace", real)
        rekey(path)
        assert _state(path) == expected, writes[stop]


def test_dry_run_counts_and_writes_nothing(tmp_path, version, capsys):
    path = _prepare(tmp_path, version)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert main(["canonicalize", "--db-file", path, "--dry-run"]) == 0
    assert "records before 3, after 3, changed 2" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_the_same_version_adds_no_file(tmp_path, version):
    path = _db(tmp_path)
    canonicalize(path)
    first = _state(path)
    canonicalize(path)
    assert _state(path) == first
    assert not list(tmp_path.glob("*.bak")) and not (tmp_path / "db.titles.json").exists()


# the digests that mediavocab with title version 1 gives (2.0.1a3)
@pytest.mark.parametrize("title,digest", [
    ("Left Behind", "9b0042ac3a18836a6b35e82a1f033cf344bbf2c1"),
    ("Café (Live) [2001]", "bee2bd54c6dfe7041353977eade613fb83e3146a"),
    ("Song feat. Someone", "3b460fa4a6fff70958d6125e607ee896769bbc3f"),
    ("!!!", "5fdf153f38304ebc60209e65c5a172b3a5c7e632"),
    ("The Ft. Worth", "6b5696b26a81b1bdc071599b88ce39397328fcf6"),
])
def test_version_one_hash(title, digest):
    from media_archivist.rekey import hash_v1
    assert hash_v1(Signals(title=title, artist="Déjà Vu", year=1999, runtime=100.4)) == digest


class _Speaks(MetadataProvider):
    name = "language-stub"
    media: set = set()
    language = "eng"

    def is_available(self):
        return True

    def lookup(self, signals):
        return ProviderMatch(provider=self.name, confidence=1.0,
                             signals=signals.model_copy(update={"language": self.language}))


def test_two_spellings_of_a_language_become_one_record(tmp_path, version, monkeypatch):
    _REGISTRY.clear()
    register(_Speaks())
    path = _db(tmp_path, {"one": "Gift Box"})
    canonicalize(path)
    monkeypatch.setattr(_Speaks, "language", "en")
    db = EnvelopeJsonStorage(path)
    db[_url("two")] = {"source": "bandcamp", "url": _url("two"), "title": "Gift Box",
                       "artist": "A", "duration": 100}  # no row holds a language
    db.store()
    canonicalize(path)  # the old row is asked again, so a third run is not needed
    assert len(load_canonical(path).records) == 2

    version(2)
    canonicalize(path)

    (record,) = load_canonical(path).records.values()
    assert record.canonical_id == signal_hash(record.signals)
    assert set(_stamps(path).values()) == {record.canonical_id}
    assert sorted(record.members) == sorted([_rid("one"), _rid("two")])


@pytest.mark.parametrize("field,value", [
    ("content_form", ContentForm.TRAILER),
    ("country", "United States"),
    ("edition", "Director's   Cut"),
])
def test_a_stored_signal_that_hashes_in_a_new_way_moves_the_id(tmp_path, version, field, value):
    path = _db(tmp_path, {"film": "Tenet", "other": "Other"})
    canonicalize(path)
    sidecar = load_canonical(path)
    old = _stamps(path)["other"]
    record = sidecar.records.pop(old)
    record.signals = record.signals.model_copy(update={field: value})
    record.canonical_id = signal_hash(record.signals)  # as version 1 had stored it
    sidecar.records[record.canonical_id] = record
    save_canonical(path, sidecar)
    db = EnvelopeJsonStorage(path)
    db[_url("other")]["_meta"]["canonical_id"] = record.canonical_id
    db.store()
    stamps = _stamps(path)

    version(2)
    rekey_module.rekey(path)

    moved = load_canonical(path).records[_stamps(path)["other"]]
    assert moved.canonical_id == signal_hash(moved.signals) != stamps["other"]
    assert _stamps(path)["film"] == stamps["film"]  # no such value, so the same id


def test_a_read_after_a_stopped_run_says_what_to_run(tmp_path, version, caplog):
    path = _prepare(tmp_path, version)
    (tmp_path / "db.rekey.json").write_text("{}")
    with caplog.at_level(logging.WARNING, logger="media_archivist"):
        load_canonical(path)
        load_quarantine(path)
        load_entities(path)
    lines = [r.getMessage() for r in caplog.records if "stopped" in r.getMessage()]
    assert len(lines) == 1 and f"media-archivist canonicalize --db-file {path}" in lines[0]


def _held(tmp_path, version):
    """"Left Behind" and "Left 4 Dead" in one record, held after the move."""
    path = _db(tmp_path, {"behind": "Left Behind", "dead": "Left 4 Dead"})
    canonicalize(path)
    version(2)
    canonicalize(path)
    assert list(rekey_module.held_rows(path)) == [_rid("dead")]
    return path


def _drop_meta(path, key):
    db = EnvelopeJsonStorage(path)
    db[_url(key)] = {k: v for k, v in db[_url(key)].items() if k != "_meta"}
    db.store()


def test_a_held_row_that_lost_its_stamp_gets_it_back(tmp_path, version):
    path = _held(tmp_path, version)
    record = _stamps(path)["dead"]
    _drop_meta(path, "dead")  # as `import --overwrite` leaves a row

    canonicalize(path, stamp_rows=False)
    assert _stamps(path)["dead"] is None
    canonicalize(path)

    assert _stamps(path)["dead"] == record
    assert EnvelopeJsonStorage(path)[_url("dead")]["_meta"]["canonical_status"] == "matched"
    assert len(load_canonical(path).records) == 1


def test_a_held_row_in_quarantine_gets_no_stamp(tmp_path, version):
    path = _held(tmp_path, version)
    _drop_meta(path, "dead")
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("dead")] = QuarantineEntry(row_id=_rid("dead"))
    save_quarantine(path, sidecar)

    canonicalize(path)

    assert _stamps(path)["dead"] is None


def test_a_malformed_row_does_not_stop_the_move(tmp_path, version, capsys):
    path = _db(tmp_path)
    canonicalize(path)
    db = EnvelopeJsonStorage(path)
    db[_url("tenet")] = {**db[_url("tenet")], "_meta": {"enriched": {"content_type": "music"}}}
    db.store()

    version(2)
    assert main(["canonicalize", "--db-file", path, "--dry-run"]) == 0
    assert "records before 3" in capsys.readouterr().err
    canonicalize(path)

    assert len(load_canonical(path).records) == 3
    assert _homes(path)["tenet"]  # not lost
    assert _homes(path)["shop"] == [_stamps(path)["shop"]]


def test_a_second_run_at_the_same_time_waits(tmp_path, version, monkeypatch, caplog):
    path = _prepare(tmp_path, version)
    before = (tmp_path / "db.canonical.json").read_text()
    real = _atomic.os.replace
    paused, go, errors = threading.Event(), threading.Event(), []

    def replace(a, b):
        if threading.current_thread().name == "first" and str(b).endswith("db.canonical.json"):
            paused.set()
            go.wait(20)
        real(a, b)

    def run():
        try:
            rekey_module.rekey(path)
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(_atomic.os, "replace", replace)
    first = threading.Thread(target=run, name="first")
    second = threading.Thread(target=run, name="second")
    first.start()
    assert paused.wait(20)
    second.start()
    second.join(1)
    go.set()
    first.join(20)
    second.join(20)

    assert not errors
    assert (tmp_path / "db.canonical.json.before-title-v2.bak").read_text() == before
    assert "waits for another run" in caplog.text


def test_a_link_of_a_person_moves_with_the_ids(tmp_path, version):
    path = _db(tmp_path)
    canonicalize(path)
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("tenet")] = QuarantineEntry(row_id=_rid("tenet"))
    save_quarantine(path, sidecar)
    assert quarantine_resolve(path, _rid("tenet"), _stamps(path)["shop"])
    before = _homes(path)["tenet"]

    version(2)
    canonicalize(path)

    moved = _stamps(path)["shop"]
    assert moved not in before and moved in _homes(path)["tenet"]
    assert rekey_module.held_rows(path)[_rid("tenet")] == moved
    assert rekey_module.linked_rows(path) == {_rid("tenet"): moved}
