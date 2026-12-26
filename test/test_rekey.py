# SPDX-License-Identifier: Apache-2.0
"""A record keeps its ID; ``<db>.aliases.json`` leads to it. Offline, with stand-ins
for two title versions."""
from __future__ import annotations

import hashlib
import importlib
import itertools
import json
import logging
import random
import re
import shutil
import sys
import threading
from pathlib import Path

import mediavocab.text
import pytest
from fastapi.testclient import TestClient
from mediavocab import ContentForm, MediaType
from mediavocab.models import ExternalIds
from mediavocab.models.signals import SignalConflict, Signals, compare_signals, signal_hash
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
from media_archivist.entities import attach_work, load_entities, save_entities, upsert_entity
from media_archivist.index import Index
from media_archivist.models.canonical import stable_id
from media_archivist.models.canonical_record import QuarantineEntry
from media_archivist.models.raw import Source
from media_archivist.server.app import create_app
from media_archivist.storage import EnvelopeJsonStorage

# the module, not the function of the same name in the package
canonicalize_module = importlib.import_module("media_archivist.canonicalize")

# version 1 cuts a title at "ft" or "feat" inside a word, version 2 does not
_FEAT = {1: re.compile(r"[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]?"),
         2: re.compile(r"(?<!\w)[\(\[]?\s*\b(?:feat|ft|featuring)\b\.?\s+[^\)\]]*[\)\]]?"),
         # version 3 keeps "Ft." before the name of a place
         3: re.compile(r"(?<!\w)[\(\[]?\s*\b(?:feat|ft(?!\.?\s+(?:worth|lauderdale)\b)|featuring)\b"
                       r"\.?\s+[^\)\]]*[\)\]]?")}


@pytest.fixture
def version(monkeypatch):
    """``signal_hash`` and the title version of one mediavocab release, whole, so
    that the installed release does not count."""
    def use(number):
        def title(text):
            text = _FEAT[number].sub(" ", (text or "").lower())
            return " ".join(re.sub(r"[^\w\s]", " ", text).split())

        def tag(text):  # edition and source format
            text = (text or "").lower()
            if number == 3:
                return text
            return title(re.sub(r"\(.*?\)", " ", text)) if number == 2 else text

        def stand_in(s):
            language = (s.language or "").lower()
            if number >= 2 and language in ("eng", "english"):
                language = "en"
            country, edition = (s.country or "").upper(), (s.edition or "").lower()
            if number >= 2:
                country = "US" if country in ("USA", "UNITED STATES") else country
            if number >= 2:
                edition = tag(edition)
            name = s.title or ""
            if number == 3:  # a platform tag leaves
                name = name.replace("[PS2]", " ")
            parts = [title(name), title(s.artist),
                     str(s.year) if s.year is not None else "", country,
                     f"{round(s.runtime):d}" if s.runtime is not None else "",
                     s.medium.value if s.medium else "", language,
                     f"S{s.season}" if s.season is not None else "",
                     f"E{s.episode}" if s.episode is not None else "",
                     s.variant_kind.value if s.variant_kind else "",
                     edition, (s.region or "").upper(),
                     tag(s.source_format), (s.fanedit_subtype or "").lower()]
            if number >= 2 and s.content_form not in (None, ContentForm.PRIMARY):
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


def _rid(key, source=Source.BANDCAMP):
    return stable_id(source, _url(key))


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
    ids = {url.rsplit("/", 1)[-1]: stable_id(Source(row["source"]), url)
           for url, row in EnvelopeJsonStorage(path).items()}
    return {key: [cid for cid, rec in records.items() if row_id in rec.members]
            for key, row_id in ids.items()}


def _state(path):
    """All that a run writes, without the clock."""
    out = {}
    for name in sorted(Path(path).parent.glob("db*.json")):
        text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.+]+", "-", name.read_text())
        out[name.name] = json.loads(text)
    return out


def _aliases(path):
    return json.loads(Path(path).with_suffix(".aliases.json").read_text())["aliases"]


def _old(tmp_path, titles=TITLES):
    """A database as an older release left it: no alias file."""
    path = _db(tmp_path, titles)
    canonicalize(path)
    Path(path).with_suffix(".aliases.json").unlink()
    return path


def _bytes(tmp_path):
    return {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.suffix != ".lock"}


def test_a_new_title_version_keeps_every_id(tmp_path, version, caplog):
    path = _old(tmp_path)
    ids, stamps = set(load_canonical(path).records), _stamps(path)

    version(2)
    with caplog.at_level(logging.WARNING, logger="media_archivist"):
        canonicalize(path)
    first = _state(path)
    canonicalize(path)

    assert _state(path) == first
    assert _stamps(path) == stamps and set(load_canonical(path).records) >= ids
    (label,) = load_entities(path).entities.values()
    assert label.works == [stamps["shop"]]
    assert "To go back, use the .before-permanent-ids.bak files" in caplog.text and "retired before" in caplog.text
    assert list(tmp_path.glob("db.json.before-permanent-ids.bak"))


def _copies(tmp_path):
    """File name -> the bytes of its copy."""
    end = ".before-permanent-ids.bak"
    return {p.name[:-len(end)]: p.read_bytes() for p in tmp_path.glob(f"*{end}")}


def test_an_old_database_converts_to_the_same_files_twice_and_only_adds_two(tmp_path, version):
    path = _old(tmp_path)
    before = _bytes(tmp_path)

    version(2)
    assert rekey_module.rekey(path)
    once = _bytes(tmp_path)
    assert rekey_module.rekey(path) is None

    assert _bytes(tmp_path) == once
    copied = {f"{name}.before-permanent-ids.bak" for name in before}
    assert set(once) - set(before) == {"db.aliases.json", "db.titles.json"} | copied
    assert _copies(tmp_path) == before
    assert {name: once[name] for name in before} == before
    assert json.loads(once["db.titles.json"]) == {"title_version": 2, "opaque_ids": [], "held": {}}
    records = load_canonical(path).records
    for cid, record in records.items():
        new = signal_hash(record.signals)
        assert new == cid or _aliases(path)[new] == cid


def test_the_conversion_changes_only_the_version_of_the_titles_file(tmp_path, version):
    path = _old(tmp_path)
    marker = {"title_version": 1, "opaque_ids": ["x"], "held": {"r": "c"}, "linked": ["r"]}
    (tmp_path / "db.titles.json").write_text(json.dumps(marker))

    version(2)
    rekey_module.rekey(path)

    assert json.loads((tmp_path / "db.titles.json").read_text()) == {**marker, "title_version": 2}


def test_rows_that_version_one_joined_stay_where_they_are(tmp_path, version):
    path = _old(tmp_path, {"behind": "Left Behind", "dead": "Left 4 Dead"})
    stamps = _stamps(path)

    version(2)
    canonicalize(path)
    canonicalize(path)

    (cid,) = load_canonical(path).records
    assert _homes(path) == {"behind": [cid], "dead": [cid]} and _stamps(path) == stamps
    other = Signals(title="Left 4 Dead", artist="A", runtime=100, medium=MediaType.MUSIC)
    assert signal_hash(other) not in _aliases(path)  # a new such row gets its own record


@pytest.mark.parametrize("old", [1, 2])
def test_rows_that_version_three_tells_apart_stay_until_a_person_moves_one(tmp_path, version, old):
    version(old)
    path = _db(tmp_path, {"worth": "Live in Ft. Worth", "lauderdale": "Live in Ft. Lauderdale"})
    canonicalize(path)
    (cid,) = load_canonical(path).records
    stamps = _stamps(path)

    version(3)
    canonicalize(path)
    canonicalize(path)

    assert set(load_canonical(path).records) == {cid} and _stamps(path) == stamps
    assert _homes(path) == {"worth": [cid], "lauderdale": [cid]}

    _add(path, "since", title="Live in Ft. Lauderdale")
    canonicalize(path)
    other = _stamps(path)["since"]
    assert other != cid
    assert quarantine_resolve(path, _rid("lauderdale"), other)
    canonicalize(path)

    assert _homes(path) == {"worth": [cid], "lauderdale": [other], "since": [other]}


class _Echo(MetadataProvider):
    """Answers each title with the edition or source format that it knows for it."""
    name = "echo-stub"
    media: set = set()
    knows: dict = {}

    def is_available(self):
        return True

    def lookup(self, signals):
        return ProviderMatch(provider=self.name, confidence=1.0, signals=Signals(
            title=signals.title, artist=signals.artist, **self.knows.get(signals.title, {})))


def _version_three(version, monkeypatch):
    """Stand-in version 3, which tells apart editions that version 2 took for one."""
    version(3)

    def compare(a, b):
        differ = [name for name in ("edition", "source_format")
                  if getattr(a, name) and getattr(b, name)
                  and getattr(a, name).lower() != getattr(b, name).lower()]
        return differ or compare_signals(a, b)

    monkeypatch.setattr(canonicalize_module, "compare", compare)
    monkeypatch.setattr(rekey_module, "compare_signals", compare)


def _echoed(tmp_path, version, rows):
    """A database of title version 2 with *rows*, a title and what is known."""
    register(_Echo())
    _Echo.knows = dict(rows)
    version(2)
    path = _db(tmp_path, {str(n): title for n, (title, _) in enumerate(rows)})
    canonicalize(path)
    return path


@pytest.mark.parametrize("swap", [False, True], ids=["as-listed", "swapped"])
@pytest.mark.parametrize("rows", [
    [("[PS2] 1917", {}), ("PS2 1917", {})],
    [("Blade", {"edition": "Final Cut (2007)"}), ("blade", {"edition": "Final Cut"})],
    [("Song", {"edition": "Radio Edit ft. X"}), ("song", {"edition": "Radio Edit"})],
    [("Tape", {"source_format": "Web (2007)"}), ("tape", {"source_format": "Web"})],
], ids=["platform-tag", "edition-year", "edition-credit", "source-format"])
def test_rows_that_version_three_would_split_stay_in_their_record(
        tmp_path, version, monkeypatch, rows, swap):
    path = _echoed(tmp_path, version, rows[::-1] if swap else rows)
    (cid,) = load_canonical(path).records
    stamps = _stamps(path)

    _version_three(version, monkeypatch)
    canonicalize(path)
    canonicalize(path)

    assert set(load_canonical(path).records) == {cid} and _stamps(path) == stamps
    assert _homes(path) == {"0": [cid], "1": [cid]}


def test_two_records_that_become_equal_stay_and_a_new_row_goes_to_the_same_one(
        tmp_path, version, monkeypatch):
    rows = [("[PS2] 2001", {}), ("2001", {})]
    (tmp_path / "first").mkdir()
    path = _echoed(tmp_path / "first", version, rows)
    ids = _stamps(path)
    copy = shutil.copytree(tmp_path / "first", tmp_path / "second") / "db.json"

    _version_three(version, monkeypatch)
    chosen = []
    for database in (path, str(copy)):
        canonicalize(database)
        assert _stamps(database) == ids and len(load_canonical(database).records) == 2
        for key in ("new-0", "new-1"):
            _add(database, key, title=rows[int(key[-1])][0])
        canonicalize(database)
        assert len(load_canonical(database).records) == 2
        chosen.append({key: _stamps(database)[key] for key in ("new-0", "new-1")})

    assert chosen[0] == chosen[1] and len(set(chosen[0].values())) == 1


def test_decisions_of_a_person_are_kept(tmp_path, version):
    path = _db(tmp_path, {**TITLES, "waiting": "Swift River", "linked": "Other Name"})
    canonicalize(path)
    sidecar = load_quarantine(path)
    for key in ("behind", "waiting"):
        title = {**TITLES, "waiting": "Swift River"}[key]
        proposed = Signals(title=title, artist="A", runtime=100, year=1999)
        sidecar.entries[_rid(key)] = QuarantineEntry(
            row_id=_rid(key), candidate_canonical_id=signal_hash(proposed),
            conflicts=[SignalConflict(signal="year", ours="1", theirs="2")],
            proposed_signals=proposed)
    sidecar.entries[_rid("linked")] = QuarantineEntry(row_id=_rid("linked"))
    save_quarantine(path, sidecar)
    quarantine_reject(path, _rid("behind"))
    quarantine_resolve(path, _rid("linked"), _stamps(path)["tenet"])
    stamps = _stamps(path)
    candidate = load_quarantine(path).entries[_rid("waiting")].candidate_canonical_id

    version(2)
    rekey_module.rekey(path)

    records = load_canonical(path).records
    assert records[stamps["behind"]].members == [_rid("behind")]
    assert _rid("linked") in records[stamps["tenet"]].members
    assert _stamps(path)["behind"] == stamps["behind"]
    assert _stamps(path)["linked"] == stamps["tenet"]
    waiting = load_quarantine(path).entries[_rid("waiting")]
    assert waiting.candidate_canonical_id == candidate and waiting.conflicts[0].signal == "year"
    assert stamps["behind"] not in _aliases(path).values()  # a rejected proposal leads nowhere


def _prepare(tmp_path, version):
    tmp_path.mkdir(exist_ok=True)
    version(1)
    path = _old(tmp_path)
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
    names = [Path(w).name for w in writes]
    assert names[-2:] == ["db.aliases.json", "db.titles.json"]
    assert len(names) > 4 and all(n.endswith(".before-permanent-ids.bak") for n in names[:-2])
    whole_copies = _copies(tmp_path / "whole")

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
        # the clock and the row order differ between two databases, the names do not
        assert set(_copies(tmp_path / str(stop))) == set(whole_copies)


def test_the_way_back_gives_the_database_from_before(tmp_path, version):
    path = _old(tmp_path)
    (tmp_path / "db.titles.json").write_text(
        json.dumps({"title_version": 1, "opaque_ids": [], "held": {}}))
    before = _bytes(tmp_path)
    version(2)
    canonicalize(path)

    _go_back(tmp_path)

    assert _bytes(tmp_path) == before


def test_the_first_copy_is_never_replaced(tmp_path, version):
    path = _old(tmp_path)
    version(2)
    canonicalize(path)
    first = _copies(tmp_path)
    assert "db.json" in first
    _add(path, "later")
    canonicalize(path)
    (tmp_path / "db.aliases.json").unlink()

    canonicalize(path)

    assert _copies(tmp_path) == first


def _go_back(tmp_path):
    """The steps of docs/canonical.md, in their order."""
    copies = _copies(tmp_path)
    assert "db.json" in copies
    for name in ("db.aliases.json", "db.canonical.json", "db.quarantine.json",
                 "db.entities.json", "db.titles.json"):
        if name not in copies:
            (tmp_path / name).unlink(missing_ok=True)
    for name in copies:
        (tmp_path / f"{name}.before-permanent-ids.bak").replace(tmp_path / name)


@pytest.mark.parametrize("number", [1, 2], ids=["same-title-version", "new-title-version"])
def test_copies_of_an_earlier_conversion_are_left_and_rows_added_since_come_back(
        tmp_path, version, number):
    path = _old(tmp_path)
    old = {}
    for name in ("db.json", "db.canonical.json", "db.quarantine.json", "db.entities.json"):
        for n in (1, 2):
            old[f"{name}.before-title-v{n}.bak"] = f"old {name}".encode()
    for name, data in old.items():
        (tmp_path / name).write_bytes(data)
    _add(path, "since", title="Added Since")
    canonicalize(path)
    # an older release made neither an alias file nor these copies
    Path(path).with_suffix(".aliases.json").unlink()
    for copy in tmp_path.glob("*.before-permanent-ids.bak"):
        copy.unlink()
    before = _bytes(tmp_path)

    version(number)
    canonicalize(path)
    assert _url("since").encode() in _copies(tmp_path)["db.json"]
    _go_back(tmp_path)

    assert _bytes(tmp_path) == before  # the old .bak files too
    assert _url("since") in (tmp_path / "db.json").read_text()


def test_a_later_title_version_makes_its_own_copies(tmp_path, version):
    version(1)
    path = _old(tmp_path)
    canonicalize(path)
    for copy in tmp_path.glob("*.bak"):
        copy.unlink()
    before = _bytes(tmp_path)

    version(2)
    canonicalize(path)

    assert json.loads((tmp_path / "db.titles.json").read_text())["title_version"] == 2
    assert _version_copies(tmp_path, 2) == before
    assert not list(tmp_path.glob("*.before-permanent-ids.bak"))


@pytest.mark.parametrize("fault", ["no space", "failed copy"])
def test_no_copy_no_conversion(tmp_path, version, monkeypatch, fault):
    path = _old(tmp_path)
    before = _bytes(tmp_path)
    version(2)
    if fault == "no space":
        usage = shutil.disk_usage(tmp_path)._replace(free=10)
        monkeypatch.setattr(rekey_module.shutil, "disk_usage", lambda _: usage)
    else:
        def fail(source, target):
            Path(target).write_bytes(b"half")
            raise OSError("disk fault")

        monkeypatch.setattr(rekey_module.shutil, "copyfile", fail)

    with pytest.raises(rekey_module.BackupError, match=r"db\.(canonical\.)?json"):
        canonicalize(path)

    assert _bytes(tmp_path) == before


def test_dry_run_counts_and_writes_nothing(tmp_path, version, capsys):
    path = _prepare(tmp_path, version)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert main(["canonicalize", "--db-file", path, "--dry-run"]) == 0
    assert "title version 1 -> 2: records 3" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_the_same_version_adds_no_file(tmp_path, version):
    path = _db(tmp_path)
    canonicalize(path)
    first = _state(path)
    canonicalize(path)
    assert _state(path) == first
    assert not (tmp_path / "db.titles.json").exists()


class _Speaks(MetadataProvider):
    name = "language-stub"
    media: set = set()
    language = "eng"

    def is_available(self):
        return True

    def lookup(self, signals):
        return ProviderMatch(provider=self.name, confidence=1.0,
                             signals=signals.model_copy(update={"language": self.language}))


def test_two_records_with_one_new_fingerprint_both_stay(tmp_path, version, caplog):
    _REGISTRY.clear()
    register(_Speaks())
    path = _db(tmp_path, {"one": "Gift Box", "two": "Gift Box"})
    db = EnvelopeJsonStorage(path)
    row = db.pop(_url("two"))
    db.store()
    canonicalize(path)
    # a second record that differs only in the spelling of the language
    sidecar = load_canonical(path)
    (record,) = sidecar.records.values()
    sidecar.records["second"] = record.model_copy(deep=True, update={
        "canonical_id": "second", "members": [_rid("two")],
        "signals": record.signals.model_copy(update={"language": "en"})})
    save_canonical(path, sidecar)
    db = EnvelopeJsonStorage(path)
    db[_url("two")] = {**row, "_meta": {"canonical_id": "second", "canonical_status": "matched"}}
    db.store()
    stamps, homes = _stamps(path), _homes(path)
    Path(path).with_suffix(".aliases.json").unlink()

    version(2)
    with caplog.at_level(logging.WARNING, logger="media_archivist"):
        canonicalize(path)

    assert _stamps(path) == stamps and _homes(path) == homes
    records = load_canonical(path).records
    oldest = min(records.values(), key=lambda r: (r.created, r.canonical_id))
    shared = signal_hash(oldest.signals)
    assert _aliases(path)[shared] == oldest.canonical_id
    assert "fingerprints that two or more records share 1" in caplog.text
    reordered = dict(sorted(records.items(), reverse=True))
    assert rekey_module.load_aliases(path, reordered) == _aliases(path)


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
    (cid,) = load_canonical(path).records
    version(2)
    (tmp_path / "db.titles.json").write_text(json.dumps(
        {"title_version": 2, "opaque_ids": [], "held": {_rid("dead"): cid}}))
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
    assert "records 2" not in capsys.readouterr().err
    canonicalize(path)

    assert _homes(path)["tenet"]  # not lost
    assert _homes(path)["shop"] == [_stamps(path)["shop"]]


def test_a_second_run_at_the_same_time_waits(tmp_path, version, monkeypatch, caplog):
    path = _prepare(tmp_path, version)
    real = _atomic.os.replace
    paused, go, errors = threading.Event(), threading.Event(), []

    def replace(a, b):
        if threading.current_thread().name == "first" and str(b).endswith("db.aliases.json"):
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
    assert "waits for another run" in caplog.text


def test_the_journal_of_an_older_release_is_finished(tmp_path, version):
    path = _db(tmp_path, {"one": "Gift Box"})
    canonicalize(path)
    old = _stamps(path)["one"]
    canonical = load_canonical(path).model_dump(mode="json")
    canonical["records"] = {"new": {**canonical["records"][old], "canonical_id": "new"}}
    (tmp_path / "db.rekey.json").write_text(json.dumps({
        "title_version": 1, "opaque_ids": [], "held": {}, "canonical": canonical,
        "stamps": {_url("one"): [old, "new"]}}))

    canonicalize(path)

    assert _stamps(path)["one"] == "new" and not (tmp_path / "db.rekey.json").exists()


# -- a record that learns, and rows that move -------------------------------

class _Knows(MetadataProvider):
    """Adds the next of ``answers`` to the signals, one answer for each lookup."""
    name = "knows-stub"
    media: set = set()
    answers = None

    def is_available(self):
        return True

    def lookup(self, signals):
        return ProviderMatch(provider=self.name, confidence=1.0,
                             signals=signals.model_copy(update=next(self.answers)))


@pytest.fixture
def knows(monkeypatch):
    """``knows(a, b)`` makes the provider answer *a*, then *b*, then *a* again."""
    _REGISTRY.clear()
    register(_Knows())

    def say(*answers):
        monkeypatch.setattr(_Knows, "answers", itertools.cycle(answers or ({},)))

    say()
    return say


def _add(path, key, title="Gift Box", runtime=100):
    db = EnvelopeJsonStorage(path)
    db[_url(key)] = {"source": "bandcamp", "url": _url(key), "title": title,
                     "artist": "A", "duration": runtime}
    db.store()


@pytest.mark.parametrize("fact", [{"year": 1990}, {"runtime": 101}, {"country": "PT"}],
                         ids=["year", "runtime", "country"])
def test_a_record_that_learns_a_fact_keeps_its_id_and_is_found(tmp_path, knows, fact):
    path = _db(tmp_path, {"one": "Gift Box"})
    if "runtime" in fact:  # the row has no runtime yet
        db = EnvelopeJsonStorage(path)
        db[_url("one")] = {k: v for k, v in db[_url("one")].items() if k != "duration"}
        db.store()
    canonicalize(path)
    (cid,) = load_canonical(path).records

    knows(fact)
    canonicalize(path)
    canonicalize(path)

    (record,) = load_canonical(path).records.values()
    assert record.canonical_id == cid == _stamps(path)["one"]
    assert all(getattr(record.signals, key) == value for key, value in fact.items())
    assert _aliases(path)[signal_hash(record.signals)] == cid
    # a new row that gives the learned fingerprint goes there
    _add(path, "two", runtime=fact.get("runtime", 100))
    canonicalize(path)
    assert list(load_canonical(path).records) == [cid] and _stamps(path)["two"] == cid


@pytest.mark.parametrize("years", [(1990, 2005), (2005, 1990)], ids=["older-first", "newer-first"])
def test_two_rows_that_learn_different_years_part(tmp_path, knows, years):
    path = _db(tmp_path, {"one": "Gift Box", "two": "Gift Box"})
    canonicalize(path)
    (cid,) = load_canonical(path).records

    knows(*({"year": year} for year in years))
    canonicalize(path)

    records = load_canonical(path).records
    homes = _homes(path)
    assert homes["one"] == [cid] and len(records) == 2
    (other,) = homes["two"]
    assert [records[cid].signals.year, records[other].signals.year] == list(years)
    assert _stamps(path) == {"one": cid, "two": other}
    first = _state(path)
    canonicalize(path)
    assert _state(path) == first


def _two_records(tmp_path, knows, rows):
    """Rows of one title; the provider gives the last one the year 1999."""
    path = _db(tmp_path, {key: "Gift Box" for key in rows})
    knows(*({} for _ in rows[:-1]), {"year": 1999})
    canonicalize(path)
    plain, dated = _stamps(path)[rows[0]], _stamps(path)[rows[-1]]
    assert plain != dated
    return path, plain, dated


def test_a_row_whose_key_names_another_record_goes_there(tmp_path, knows):
    path, plain, dated = _two_records(tmp_path, knows, ["one", "two", "three"])

    knows({"year": 1999}, {}, {"year": 1999})
    canonicalize(path)

    assert _homes(path) == {"one": [dated], "two": [plain], "three": [dated]}
    assert set(load_canonical(path).records) == {plain, dated}


def test_the_record_that_its_last_row_leaves_becomes_an_alias(tmp_path, knows, capsys):
    path, plain, dated = _two_records(tmp_path, knows, ["one", "two"])
    sidecar = load_canonical(path)
    sidecar.records[plain].add_relation(EntityRole.LABEL, "e1")
    save_canonical(path, sidecar)
    rekey_module.save_aliases(path, {"retired-before": plain})
    entities = load_entities(path)
    entity_id = upsert_entity(entities, ProviderEntity(name="Acme", role=EntityRole.LABEL))
    attach_work(entities, entity_id, plain)
    save_entities(path, entities)

    knows({"year": 1999})
    canonicalize(path)

    records = load_canonical(path).records
    assert list(records) == [dated] and records[dated].relations[EntityRole.LABEL] == ["e1"]
    assert _aliases(path)[plain] == dated and _aliases(path)["retired-before"] == dated
    assert main(["entities-show", "--db-file", path, "--entity-id", entity_id]) == 0
    assert [w["canonical_id"] for w in json.loads(capsys.readouterr().out)["works"]] == [dated]


def test_a_stop_between_the_aliases_and_the_records_loses_no_id(tmp_path, knows, monkeypatch):
    path, plain, dated = _two_records(tmp_path, knows, ["one", "two"])
    real = canonicalize_module.save_canonical

    def stop(*_):
        raise OSError("stopped")

    knows({"year": 1999})
    monkeypatch.setattr(canonicalize_module, "save_canonical", stop)
    with pytest.raises(OSError, match="stopped"):
        canonicalize(path)
    monkeypatch.setattr(canonicalize_module, "save_canonical", real)
    canonicalize(path)

    assert list(load_canonical(path).records) == [dated] and _aliases(path)[plain] == dated


@pytest.mark.parametrize("text", ["{", "[]", '{"version": 2, "aliases": {}}',
                                  '{"version": 1, "aliases": {"a": 1}}'])
def test_an_unreadable_alias_file_is_named_and_nothing_is_written(tmp_path, knows, text):
    path = _db(tmp_path, {"one": "Gift Box"})
    canonicalize(path)
    (tmp_path / "db.aliases.json").write_text(text)
    _add(path, "two")
    before = _bytes(tmp_path)

    with pytest.raises(rekey_module.AliasFileError, match="db.aliases.json"):
        canonicalize(path)

    assert _bytes(tmp_path) == before


def test_a_missing_alias_file_is_built_again_and_no_record_is_doubled(tmp_path, knows, caplog):
    path = _db(tmp_path, {"one": "Gift Box"})
    canonicalize(path)
    knows({"year": 1990})
    canonicalize(path)
    (cid,) = load_canonical(path).records
    (tmp_path / "db.aliases.json").unlink()

    _add(path, "two")
    with caplog.at_level(logging.WARNING, logger="media_archivist"):
        canonicalize(path)

    assert list(load_canonical(path).records) == [cid] and _stamps(path)["two"] == cid
    assert "does not know the ids that were retired" in caplog.text


def _retired(tmp_path, knows):
    """One record, and a row stamp and an alias with an id that was retired."""
    path = _db(tmp_path, {"shop": "Gift Shop", "other": "Other"})
    canonicalize(path)
    cid = _stamps(path)["shop"]
    rekey_module.save_aliases(path, {"retired": cid})
    db = EnvelopeJsonStorage(path)
    db[_url("shop")]["_meta"]["canonical_id"] = "retired"
    db.store()
    sidecar = load_canonical(path)
    sidecar.records[cid].external_ids = ExternalIds(musicbrainz_recording="r1")
    save_canonical(path, sidecar)
    return path, cid


def test_a_row_stamp_with_a_retired_id_finds_the_record(tmp_path, knows):
    path, _ = _retired(tmp_path, knows)

    entry = Index(path).get(_rid("shop"))

    assert entry.canonical_id == "retired"  # the value does not change
    assert entry.external_ids.musicbrainz_recording == "r1"


def test_a_decision_takes_a_retired_id(tmp_path, knows):
    path, cid = _retired(tmp_path, knows)

    assert quarantine_resolve(path, _rid("other"), "retired")

    assert _rid("other") in load_canonical(path).records[cid].members
    assert _stamps(path)["other"] == cid


def test_a_candidate_that_was_retired_is_accepted_into_the_record(tmp_path, knows):
    path, cid = _retired(tmp_path, knows)
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("other")] = QuarantineEntry(row_id=_rid("other"),
                                                     candidate_canonical_id="retired")
    save_quarantine(path, sidecar)

    assert quarantine_resolve(path, _rid("other"))

    assert _stamps(path)["other"] == cid


@pytest.mark.parametrize("route", ["/quarantine/{}/accept?canonical_id=retired",
                                   "/ui/quarantine/{}/accept"], ids=["api", "web"])
def test_the_server_takes_a_retired_id(tmp_path, knows, route):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    path, cid = _retired(tmp_path, knows)
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("other")] = QuarantineEntry(row_id=_rid("other"),
                                                     candidate_canonical_id="retired")
    save_quarantine(path, sidecar)

    with TestClient(create_app(path)) as client:
        reply = client.post(route.format(_rid("other")))
        page = client.get(f"/ui/entries/{_rid('shop')}")

    assert reply.status_code == 200 and page.status_code == 200
    if route.startswith("/ui"):
        assert f"canon:{cid}" in reply.text
    assert _stamps(path)["other"] == cid


def _row(path, key, title="Gift Box", runtime=None, year=None):
    """Write the row *key*, of a source that has a year and is music without a
    duration. A fact that is ``None`` is not in the row."""
    db = EnvelopeJsonStorage(path)
    old = db.get(_url(key)) or {}
    row = {"source": "youtube_music", "url": _url(key), "title": title, "artist": "A",
           "duration": runtime, "year": year, "_meta": old.get("_meta")}
    db[_url(key)] = {k: v for k, v in row.items() if v is not None}
    db.store()


def _record_of(path, key):
    (cid,) = _homes(path)[key]
    return cid


@pytest.mark.parametrize("twelve_first", [False, True], ids=["new-title", "title-with-a-record"])
def test_a_retitled_row_does_not_join_two_works(tmp_path, twelve_first):
    """The two titles are alike enough for ``compare``."""
    path = str(tmp_path / "db.json")
    _row(path, "a", "Night Show Episode 11")
    if twelve_first:
        _row(path, "other", "Night Show Episode 12")
    canonicalize(path)
    eleven = _record_of(path, "a")

    _row(path, "a", "Night Show Episode 12")
    canonicalize(path)
    _row(path, "b", "Night Show Episode 11")
    _row(path, "c", "Night Show Episode 12")
    canonicalize(path)

    twelve = _record_of(path, "a")
    assert twelve != eleven and _record_of(path, "c") == twelve
    assert _record_of(path, "b") == eleven  # the old id still names episode 11
    assert load_canonical(path).records[eleven].signals.title == "Night Show Episode 11"


def test_a_record_that_learns_the_fingerprint_of_another_joins_it(tmp_path):
    path = str(tmp_path / "db.json")
    _row(path, "a")
    _row(path, "b", runtime=203, year=2005)
    canonicalize(path)
    ids = {_record_of(path, "a"), _record_of(path, "b")}
    assert len(ids) == 2

    for facts in ({"runtime": 203}, {"year": 2005}, {"runtime": 203, "year": 2005}):
        _row(path, "a", **facts)
        canonicalize(path)

    (cid,) = load_canonical(path).records
    assert cid in ids and _homes(path) == {"a": [cid], "b": [cid]}
    records = load_canonical(path).records
    for old in ids:
        assert rekey_module.resolve(old, records, _aliases(path)) == cid


def test_an_accept_takes_a_matched_row_out_of_its_old_record(tmp_path):
    path = _db(tmp_path)
    canonicalize(path)
    sidecar = load_quarantine(path)
    proposed = Signals(title="Tenet", artist="A", runtime=100, year=1999, medium=MediaType.MUSIC)
    sidecar.entries[_rid("tenet")] = QuarantineEntry(
        row_id=_rid("tenet"), candidate_canonical_id=signal_hash(proposed),
        proposed_signals=proposed)
    save_quarantine(path, sidecar)

    quarantine_resolve(path, _rid("tenet"))

    assert _record_of(path, "tenet") == signal_hash(proposed) == _stamps(path)["tenet"]


def _break(tmp_path, monkeypatch, fault):
    path = _old(tmp_path)
    if fault == "no-room":
        monkeypatch.setattr(rekey_module.shutil, "disk_usage",
                            lambda folder: shutil._ntuple_diskusage(1, 1, 0))
        return path, "no room to copy"
    Path(path).with_suffix(".aliases.json").write_text("{")
    return path, "db.aliases.json cannot be read"


@pytest.mark.parametrize("command, fault", [
    (["canonicalize"], "no-room"),
    (["canonicalize"], "bad-aliases"),
    (["quarantine-resolve", "--row-id", "x", "--canonical-id", "y"], "bad-aliases"),
    (["quarantine-reject", "--row-id", _rid("tenet")], "bad-aliases"),
])
def test_the_command_says_in_one_line_why_it_stops(tmp_path, monkeypatch, capsys,
                                                   command, fault):
    path, message = _break(tmp_path, monkeypatch, fault)
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("tenet")] = QuarantineEntry(row_id=_rid("tenet"))
    save_quarantine(path, sidecar)
    capsys.readouterr()

    assert main([*command, "--db-file", path]) == 1

    errors = [line for line in capsys.readouterr().err.splitlines() if line.startswith("error:")]
    assert len(errors) == 1 and message in errors[0]


@pytest.mark.parametrize("url, fault, status", [
    ("/canonicalize", "no-room", 507),
    ("/ui/canonicalize", "no-room", 200),  # htmx shows a 200 only
    ("/canonicalize", "bad-aliases", 400),
    ("/quarantine/x/accept", "bad-aliases", 409),
    ("/quarantine/{}/reject", "bad-aliases", 409),
    ("/ui/quarantine/x/accept", "bad-aliases", 409),
])
def test_the_server_says_why_it_stops(tmp_path, monkeypatch, url, fault, status):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    path, message = _break(tmp_path, monkeypatch, fault)
    sidecar = load_quarantine(path)
    sidecar.entries[_rid("tenet")] = QuarantineEntry(row_id=_rid("tenet"))
    save_quarantine(path, sidecar)

    with TestClient(create_app(path), raise_server_exceptions=False) as client:
        reply = client.post(url.format(_rid("tenet")),
                            json={} if url == "/canonicalize" else None)

    assert reply.status_code == status and message in reply.text


def _video(path, key, title="Intro", artist=None, runtime=None, year=None, label=None):
    """Write a YouTube row: music with an artist and a duration, else generic."""
    db = EnvelopeJsonStorage(path)
    meta = dict((db.get(_url(key)) or {}).get("_meta") or {})
    meta.pop("medium", None)
    if label:
        meta["medium"] = label
    row = {"source": "youtube", "url": _url(key), "title": title, "author": artist,
           "duration": runtime, "published": year and f"{year}-01-01", "_meta": meta or None}
    db[_url(key)] = {k: v for k, v in row.items() if v is not None}
    db.store()


def _propose(path, row_id, **change):
    """Put the row into quarantine; the proposal is its signals with *change*."""
    proposed = canonicalize_module.signals_from_entry(
        next(e for e in Index(path).view() if e.id == row_id)).model_copy(update=change)
    sidecar = load_quarantine(path)
    sidecar.entries[row_id] = QuarantineEntry(
        row_id=row_id, candidate_canonical_id=signal_hash(proposed), proposed_signals=proposed)
    save_quarantine(path, sidecar)


def test_a_reject_stays_when_a_person_links_a_row_into_its_record(tmp_path):
    path = str(tmp_path / "db.json")
    _row(path, "a")
    _row(path, "r")
    _row(path, "x", "Other")
    canonicalize(path)
    _propose(path, _rid("r", Source.YOUTUBE_MUSIC), year=2005)
    quarantine_reject(path, _rid("r", Source.YOUTUBE_MUSIC))
    rejected = _record_of(path, "r")
    quarantine_resolve(path, _rid("x", Source.YOUTUBE_MUSIC), rejected)

    _row(path, "a", year=2005)
    canonicalize(path)

    assert _record_of(path, "a") != rejected == _record_of(path, "r")


def test_a_second_reject_in_the_same_second_keeps_the_link(tmp_path, monkeypatch):
    monkeypatch.setattr(canonicalize_module, "_utcnow", lambda: "2026-01-01T00:00:00+00:00")
    path = str(tmp_path / "db.json")
    _row(path, "r")
    _row(path, "x", "Other")
    canonicalize(path)
    r, x = _rid("r", Source.YOUTUBE_MUSIC), _rid("x", Source.YOUTUBE_MUSIC)
    _propose(path, r, year=2005)
    quarantine_reject(path, r)
    first = _record_of(path, "r")
    quarantine_resolve(path, x, first)

    _propose(path, r, year=2005)
    quarantine_reject(path, r)
    canonicalize(path)
    canonicalize(path)

    assert _record_of(path, "x") == first != _record_of(path, "r")


def test_one_run_leaves_no_retired_id_in_a_stamp(tmp_path):
    path = str(tmp_path / "db.json")
    _row(path, "b", runtime=203, year=2005)
    _row(path, "a")
    canonicalize(path)
    _row(path, "a", runtime=203)
    canonicalize(path)

    _row(path, "a", runtime=203, year=2005)  # joins the record of b, which was handled
    canonicalize(path)

    records = load_canonical(path).records
    assert len(records) == 1 and set(_stamps(path).values()) == set(records)


def test_a_row_that_learns_its_artist_keeps_its_id(tmp_path):
    path = str(tmp_path / "db.json")
    _video(path, "v")
    canonicalize(path)
    cid = _record_of(path, "v")

    _video(path, "v", artist="The xx")
    canonicalize(path)

    assert _record_of(path, "v") == cid
    assert load_canonical(path).records[cid].signals.artist == "The xx"


def test_a_row_without_an_artist_does_not_pull_two_artists_together(tmp_path):
    path = str(tmp_path / "db.json")
    _video(path, "x", artist="The xx")
    _video(path, "m", artist="M83")
    canonicalize(path)
    xx, m83 = _record_of(path, "x"), _record_of(path, "m")

    _video(path, "x")  # it loses its artist: two records fit, it stays
    canonicalize(path)
    assert (_record_of(path, "x"), _record_of(path, "m")) == (xx, m83)
    _video(path, "v")
    canonicalize(path)

    assert _record_of(path, "m") == m83 and _record_of(path, "v") != m83
    records = load_canonical(path).records
    assert records[m83].members == [_rid("m", Source.YOUTUBE)]
    assert records[m83].signals.artist == "M83"


@pytest.mark.parametrize("before, after", [
    ({}, {"artist": "The xx"}),                          # generic to music
    ({"artist": "The xx"}, {"artist": "The xx", "label": "series"}),
], ids=["learns-to-be-music", "label"])
def test_a_change_of_medium_takes_the_id_and_nothing_else(tmp_path, before, after):
    path = str(tmp_path / "db.json")
    _video(path, "v", "Gift Shop", runtime=100, **before)
    canonicalize(path)
    old = _record_of(path, "v")
    sidecar = load_canonical(path)
    sidecar.records[old].external_ids = ExternalIds(musicbrainz_recording="OLD")
    save_canonical(path, sidecar)
    _REGISTRY.clear()  # no provider speaks for the new medium

    _video(path, "v", "Gift Shop", runtime=100, **after)
    canonicalize(path)

    new = _record_of(path, "v")
    records = load_canonical(path).records
    assert set(records) == {new} and new != old
    assert _aliases(path)[old] == new and records[new].external_ids.musicbrainz_recording is None
    assert _stamps(path)["v"] == new


def test_a_record_that_keeps_a_row_is_not_retired_by_a_change_of_medium(tmp_path):
    path = str(tmp_path / "db.json")
    _video(path, "v", runtime=100)
    _video(path, "w", runtime=100)
    canonicalize(path)
    old = _record_of(path, "v")

    _video(path, "v", runtime=100, label="series")
    canonicalize(path)

    assert _record_of(path, "w") == old and old not in _aliases(path)
    assert _record_of(path, "v") != old


def _set_label(path, label):
    _video(path, "v", artist="A", runtime=100, label=label)


def _music_then_series(path):
    """A video that was music and is a series: its two record ids."""
    ids = []
    for label in (None, "series"):
        _set_label(path, label)
        canonicalize(path)
        ids.append(_record_of(path, "v"))
    return ids


def _to_movie(path):
    _set_label(path, "movie")
    canonicalize(path)


def _accept_another_year(path):
    quarantine_resolve(path, _rid("v", Source.YOUTUBE))


def _to_music(path):
    _set_label(path, None)
    canonicalize(path)


@pytest.mark.parametrize("act, then", [
    (_to_movie, None), (_accept_another_year, None), (_to_music, "series"),
], ids=["movie", "accept-another-year", "music-and-series-again"])
def test_a_stop_at_any_write_keeps_the_retired_ids(tmp_path, monkeypatch, act, then):
    def prepare(folder):
        folder.mkdir()
        path = str(folder / "db.json")
        ids = _music_then_series(path)
        if act is _accept_another_year:
            _propose(path, _rid("v", Source.YOUTUBE), year=1999)
        return path, ids

    real, writes = _atomic.os.replace, []
    path, _ = prepare(tmp_path / "whole")
    monkeypatch.setattr(_atomic.os, "replace", lambda a, b: (writes.append(b), real(a, b)))
    act(path)
    monkeypatch.setattr(_atomic.os, "replace", real)

    lost = []
    for stop in range(len(writes)):
        path, ids = prepare(tmp_path / str(stop))
        left = [stop]

        def replace(a, b):
            if not left[0]:
                raise OSError("stopped")
            left[0] -= 1
            real(a, b)

        monkeypatch.setattr(_atomic.os, "replace", replace)
        with pytest.raises(OSError, match="stopped"):
            act(path)
        monkeypatch.setattr(_atomic.os, "replace", real)
        if then:
            _set_label(path, then)
        canonicalize(path)

        records, aliases = load_canonical(path).records, _aliases(path)
        for cid in ids:
            found = rekey_module.resolve(cid, records, aliases)
            if found is None or _rid("v", Source.YOUTUBE) not in records[found].members:
                lost.append((Path(writes[stop]).name, cid[:8], found and found[:8]))
    assert not lost


def test_an_accept_that_takes_the_last_row_retires_the_record(tmp_path):
    path = str(tmp_path / "db.json")
    _row(path, "t")
    canonicalize(path)
    old = _record_of(path, "t")
    _propose(path, _rid("t", Source.YOUTUBE_MUSIC), year=1999)

    quarantine_resolve(path, _rid("t", Source.YOUTUBE_MUSIC))

    records = load_canonical(path).records
    (new,) = records
    assert new != old and _aliases(path)[old] == new == _stamps(path)["t"]


def _agrees(path, key, source=Source.YOUTUBE):
    """The record of the row *key* does not disagree with the row."""
    entry = next(e for e in Index(path).view() if e.id == _rid(key, source))
    record = load_canonical(path).records[_record_of(path, key)]
    return not compare_signals(record.signals, canonicalize_module.signals_from_entry(entry))


def test_the_fingerprint_of_an_accepted_row_does_not_lead_to_another_year(tmp_path):
    path = str(tmp_path / "db.json")
    _row(path, "a", "Dune", year=1984)
    _row(path, "b", "Dune", year=2021)
    canonicalize(path)
    remake = _record_of(path, "b")
    quarantine_resolve(path, _rid("a", Source.YOUTUBE_MUSIC), remake)

    _row(path, "c", "Dune", year=1984)
    canonicalize(path)
    canonicalize(path)

    assert _record_of(path, "c") != remake == _record_of(path, "a") == _record_of(path, "b")
    assert _agrees(path, "c", Source.YOUTUBE_MUSIC)


@pytest.mark.parametrize("labels", [["series", None], ["series", "movie", "series"]],
                         ids=["music-series-music", "music-series-movie-series"])
def test_a_medium_that_comes_back_does_not_stay_in_the_record_of_another(tmp_path, labels):
    path = str(tmp_path / "db.json")
    _video(path, "v", artist="A", runtime=100)
    canonicalize(path)
    first = _record_of(path, "v")

    for label in labels:
        _video(path, "v", artist="A", runtime=100, label=label)
        canonicalize(path)
        assert _agrees(path, "v"), label
    _video(path, "new", artist="A", runtime=100)
    canonicalize(path)

    assert _agrees(path, "new") and _agrees(path, "v")
    records, aliases = load_canonical(path).records, _aliases(path)
    assert rekey_module.resolve(first, records, aliases) is not None


def test_two_rows_whose_labels_are_removed_leave_the_series_record(tmp_path):
    path = str(tmp_path / "db.json")
    for label in (None, "series", None):
        for key in ("v", "w"):
            _video(path, key, artist="A", runtime=100, label=label)
        canonicalize(path)
        assert _agrees(path, "v") and _agrees(path, "w"), label

    assert _record_of(path, "v") == _record_of(path, "w")


_EPISODES = ["Night Show Episode 11", "Night Show Episode 12", "Night Show Episode 13",
             "Harbor Lights", "Left Behind"]


def _broken_rules(path, rows):
    """What is wrong with the database, as lines."""
    out = []
    records, aliases = load_canonical(path).records, _aliases(path)
    held = rekey_module.held_rows(path)
    rejected = set(held) - set(rekey_module.linked_rows(path))
    stamps = _stamps(path)
    homes = _homes(path)
    out += [f"row {key} is in {len(homes[key])} records" for key in rows if len(homes[key]) != 1]
    out += [f"the stamp of {key} is retired" for key, cid in stamps.items() if cid not in records]
    out += [f"{kind} id of {key} leads nowhere"
            for kind, ids in (("stamp", stamps), ("held", held))
            for key, cid in ids.items() if rekey_module.resolve(cid, records, aliases) is None]
    ids = {_rid(key, Source.YOUTUBE): key for key in rows}
    signals = {e.id: canonicalize_module.signals_from_entry(e) for e in Index(path).view()}
    out += [f"row {ids[m]} disagrees with its record {cid[:8]}"
            for cid, record in records.items() for m in record.members
            if m not in held and compare_signals(record.signals, signals[m])]
    prints = {}
    for cid, record in records.items():
        for fact in ("year", "runtime"):
            values = {rows[ids[m]].get(fact) for m in record.members if m not in held}
            if len(values - {None}) > 1:
                out.append(f"{fact} conflict in {cid[:8]} {record.signals!r}: " + str(
                    {ids[m]: (rows[ids[m]], m in held) for m in record.members}))
        # a row that a person placed is passed by; a record with a rejected row never joins
        if any(m not in held for m in record.members) and rejected.isdisjoint(record.members):
            prints.setdefault(signal_hash(record.signals), []).append(
                (cid[:8], [(ids[m], rows[ids[m]]) for m in record.members]))
    out += [f"records have one fingerprint: {same}" for same in prints.values() if len(same) > 1]
    return out


def _emptied(before, path, rows):
    """Records that lost their last row to a record of the same work, and stayed."""
    records, out = load_canonical(path).records, []
    rejected = set(rekey_module.held_rows(path)) - set(rekey_module.linked_rows(path))
    for cid, was in before.items():
        if cid not in records or records[cid].members:
            continue
        for row_id in was.members:
            for new in records.values():
                a, b = records[cid].signals, new.signals
                if (row_id not in new.members or not rejected.isdisjoint(new.members)
                        or a.title != b.title or (a.artist and b.artist and a.artist != b.artist)):
                    continue
                differ = any(None is not x != y is not None
                             for x, y in ((a.year, b.year), (a.runtime, b.runtime)))
                if a.medium != b.medium or not differ:
                    out.append(f"{cid[:8]} is empty, its row is in {new.canonical_id[:8]}: {a!r} {b!r}")
    return out


@pytest.mark.parametrize("seed", [1, 2])
def test_random_changes_keep_the_rules(tmp_path, seed):
    """A row learns, loses or changes a fact, its title, artist or medium, is new,
    accepted, rejected or linked. The rules hold after each step."""
    rng = random.Random(seed)
    path = str(tmp_path / "db.json")
    rows, apart = {}, set()  # apart: a rejected row and each row it was rejected from

    for step in range(100):
        op = rng.choice(["new", "learn", "learn", "lose", "change", "retitle", "artist",
                         "medium", "accept", "reject", "link"])
        key = rng.choice(sorted(rows)) if rows else None
        if key is None or op == "new" and len(rows) < 14:
            key, op = f"r{len(rows)}", "new"
            rows[key] = {"title": rng.choice(_EPISODES[:3] + _EPISODES)}
            if rng.random() < 0.7:
                rows[key]["artist"] = "A"
            for name in ("runtime", "year"):
                if rng.random() < 0.3:
                    rows[key][name] = rng.choice({"runtime": (203, 300), "year": (1990, 2005)}[name])
        name = rng.choice(["runtime", "year"])
        others = [v for v in {"runtime": (203, 300), "year": (1990, 2005)}[name]
                  if v != rows[key].get(name)]
        if op in ("learn", "change"):
            rows[key][name] = rng.choice(others)
        elif op == "lose":
            rows[key].pop(name, None)
        elif op == "retitle":
            rows[key]["title"] = rng.choice(_EPISODES)
        elif op == "artist":
            rows[key]["artist"] = None if rows[key].get("artist") else "A"
        elif op == "medium":
            rows[key]["label"] = rng.choice([None, "series", "movie"])
        before = {cid: record for cid, record in load_canonical(path).records.items()
                  if record.members} if step else {}
        _video(path, key, **rows[key])
        canonicalize(path)
        row_id = _rid(key, Source.YOUTUBE)
        if op in ("accept", "reject"):
            was = {m for record in load_canonical(path).records.values()
                   if row_id in record.members for m in record.members} - {row_id}
            _propose(path, row_id, year=rng.choice([1990, 2005]))
            (quarantine_resolve if op == "accept" else quarantine_reject)(path, row_id)
        elif op == "link":
            quarantine_resolve(path, row_id, rng.choice(sorted(load_canonical(path).records)))
        if op in ("accept", "link"):
            apart = {pair for pair in apart if row_id not in pair}
        if op == "reject" and row_id not in rekey_module.linked_rows(path):
            apart |= {(row_id, other) for other in was}
        if op in ("accept", "reject", "link"):
            assert not _emptied(before, path, rows) or op == "reject", (step, op, key)
            canonicalize(path)

        records = load_canonical(path).records
        assert not _broken_rules(path, rows), (step, op, key)
        together = [(a[:12], b[:12]) for a, b in apart
                    if any(a in r.members and b in r.members for r in records.values())]
        assert not together, (step, op, key, "a reject was undone")
        if op != "reject":
            assert not _emptied(before, path, rows), (step, op, key)
        state = _state(path)
        canonicalize(path)
        assert _state(path) == state, (step, op, key, "a second run changed the files")


# -- a mediavocab that reports a new title version ----------------------------

INSTALLED = mediavocab.text.NORMALISE_TITLE_VERSION
HIGHER = INSTALLED + 1


def _new_version(monkeypatch, number=HIGHER):
    monkeypatch.setattr(mediavocab.text, "NORMALISE_TITLE_VERSION", number, raising=False)


def _current(tmp_path, country="Europe"):
    """A database of this release, with a record that names a country."""
    path = _db(tmp_path, {**TITLES, "waiting": "Swift River"})
    canonicalize(path)
    sidecar = load_canonical(path)
    next(iter(sidecar.records.values())).signals.country = country
    save_canonical(path, sidecar)
    quarantine = load_quarantine(path)
    quarantine.entries[_rid("waiting")] = QuarantineEntry(row_id=_rid("waiting"))
    save_quarantine(path, quarantine)
    return path


def _version_copies(tmp_path, number=HIGHER):
    end = f".before-title-version-{number}.bak"
    return {p.name[:-len(end)]: p.read_bytes() for p in tmp_path.glob(f"*{end}")}


@pytest.mark.parametrize("write", [
    lambda path: canonicalize(path),
    lambda path: quarantine_resolve(path, _rid("waiting"), _stamps(path)["tenet"]),
    lambda path: quarantine_reject(path, _rid("waiting")),
], ids=["canonicalize", "resolve", "reject"])
def test_every_writer_copies_before_a_new_title_version(tmp_path, monkeypatch, write):
    path = _current(tmp_path)
    before = _bytes(tmp_path)
    assert {"db.json", "db.canonical.json", "db.quarantine.json", "db.entities.json",
            "db.aliases.json", "db.titles.json"} <= set(before)

    _new_version(monkeypatch)
    write(path)

    assert _version_copies(tmp_path) == before


def test_the_copies_of_a_title_version_are_made_once(tmp_path, monkeypatch):
    path = _current(tmp_path)
    before = _bytes(tmp_path)
    _new_version(monkeypatch)
    canonicalize(path)
    _new_version(monkeypatch, INSTALLED)  # an older program takes its turn
    canonicalize(path)
    _new_version(monkeypatch)
    canonicalize(path)

    assert _version_copies(tmp_path) == before

    between = _bytes(tmp_path)["db.json"]
    _new_version(monkeypatch, HIGHER + 1)
    canonicalize(path)
    assert _version_copies(tmp_path, HIGHER + 1)["db.json"] == between
    assert _version_copies(tmp_path) == before


@pytest.mark.parametrize("fault", ["no space", "failed copy"])
def test_no_copy_no_write_for_a_new_title_version(tmp_path, monkeypatch, fault):
    path = _current(tmp_path)
    before = _bytes(tmp_path)
    _new_version(monkeypatch)
    if fault == "no space":
        usage = shutil.disk_usage(tmp_path)._replace(free=10)
        monkeypatch.setattr(rekey_module.shutil, "disk_usage", lambda _: usage)
    else:
        def fail(source, target):
            Path(target).write_bytes(b"half")
            raise OSError("disk fault")

        monkeypatch.setattr(rekey_module.shutil, "copyfile", fail)

    with pytest.raises(rekey_module.BackupError, match=r"db\.(canonical\.)?json"):
        quarantine_reject(path, _rid("waiting"))

    assert _bytes(tmp_path) == before


@pytest.mark.parametrize("url, data", [
    ("/quarantine/{}/reject", None),
    ("/ui/quarantine/{}/reject", None),
    ("/ui/quarantine/{}/accept", None),
    ("/ui/quarantine/bulk/reject", "row_ids"),
    ("/ui/canonicalize", None),
])
def test_the_server_says_that_the_copies_cannot_be_made(tmp_path, monkeypatch, url, data):
    path = _current(tmp_path)
    before = (tmp_path / "db.canonical.json").read_bytes()
    with TestClient(create_app(path)) as client:
        _new_version(monkeypatch)
        usage = shutil.disk_usage(tmp_path)._replace(free=10)
        monkeypatch.setattr(rekey_module.shutil, "disk_usage", lambda _: usage)
        row = _rid("waiting")
        answer = client.post(url.format(row),
                             **({"data": {"row_ids": [row]}} if data else {}))

    assert answer.status_code == (200 if url.startswith("/ui") else 507)
    assert "no room to copy" in answer.text
    assert (tmp_path / "db.canonical.json").read_bytes() == before


def test_dry_run_names_the_copies_and_their_size(tmp_path, monkeypatch, capsys):
    path = _current(tmp_path)
    before = _bytes(tmp_path)
    _new_version(monkeypatch)

    assert main(["canonicalize", "--db-file", path, "--dry-run"]) == 0

    out = capsys.readouterr().err
    assert f"title version {INSTALLED} -> {HIGHER}" in out
    size = sum(len(data) for data in before.values())
    assert f"copies {len(before)} files, {size} bytes, to *.before-title-version-{HIGHER}.bak" in out
    assert _bytes(tmp_path) == before


def test_dry_run_names_the_copies_of_the_first_conversion(tmp_path, version, capsys):
    path = _old(tmp_path)
    before = _bytes(tmp_path)
    version(2)

    assert main(["canonicalize", "--db-file", path, "--dry-run"]) == 0

    size = sum(len(data) for data in before.values())
    assert (f"copies {len(before)} files, {size} bytes, to *.before-permanent-ids.bak"
            in capsys.readouterr().err)


def _stop_after(monkeypatch, copies):
    """Stop the run after *copies* files are copied."""
    real, left = rekey_module.shutil.copyfile, [copies]

    def copy(source, target):
        if not left[0]:
            raise OSError("stopped")
        left[0] -= 1
        real(source, target)

    monkeypatch.setattr(rekey_module.shutil, "copyfile", copy)
    return lambda: monkeypatch.setattr(rekey_module.shutil, "copyfile", real)


def test_a_set_without_the_database_copy_is_made_again(tmp_path, monkeypatch):
    path = _current(tmp_path)
    _new_version(monkeypatch)
    go_on = _stop_after(monkeypatch, 3)
    with pytest.raises(rekey_module.BackupError):
        canonicalize(path)
    go_on()

    _new_version(monkeypatch, INSTALLED)  # the user goes on with the older mediavocab
    assert quarantine_resolve(path, _rid("waiting"), _stamps(path)["tenet"])
    before = _bytes(tmp_path)
    before = {name: data for name, data in before.items() if not name.endswith(".bak")}
    _new_version(monkeypatch)
    canonicalize(path)

    assert _version_copies(tmp_path) == before


@pytest.mark.parametrize("decide", [
    lambda path: quarantine_resolve(path, _rid("waiting"), _stamps(path)["tenet"]),
    lambda path: quarantine_reject(path, _rid("waiting")),
], ids=["resolve", "reject"])
def test_a_first_write_that_is_a_decision_leaves_one_set(tmp_path, monkeypatch, decide):
    path = _current(tmp_path)
    Path(path).with_suffix(".aliases.json").unlink()  # as 0.31 left it
    before = _bytes(tmp_path)
    _new_version(monkeypatch)

    decide(path)
    canonicalize(path)

    assert _copies(tmp_path) == before
    assert not _version_copies(tmp_path)


def test_the_half_copy_of_a_killed_run_is_removed(tmp_path, monkeypatch):
    path = _current(tmp_path)
    end = f"before-title-version-{HIGHER}.bak"
    left = [tmp_path / f"{name}.{end}.tmp.k1lled" for name in ("db.json", "db.canonical.json")]
    for half in left:
        half.write_bytes(b"half")
    mine = tmp_path / "db.json.notes.tmp.x"
    mine.write_text("not a copy")
    _new_version(monkeypatch)

    canonicalize(path)

    assert not any(half.exists() for half in left)
    assert mine.exists()


@pytest.mark.parametrize("name", ["db.json.before-christmas.bak.tmp.zip",
                                  "db.json.before-title-version-notes.bak.tmp.txt"])
def test_the_clean_up_takes_no_file_that_is_not_ours(tmp_path, monkeypatch, name):
    path = _current(tmp_path)
    (tmp_path / name).write_text("not a copy")
    _new_version(monkeypatch)

    canonicalize(path)

    assert (tmp_path / name).exists()


def test_a_half_copy_that_cannot_be_removed_stops_with_one_line(tmp_path, monkeypatch, capsys):
    path = _current(tmp_path)
    half = tmp_path / f"db.json.before-title-version-{HIGHER}.bak.tmp.k1lled"
    half.write_bytes(b"half")
    before = _bytes(tmp_path)
    _new_version(monkeypatch)

    def fail(self, missing_ok=False):
        raise PermissionError("not allowed")

    monkeypatch.setattr(rekey_module.Path, "unlink", fail)

    assert main(["canonicalize", "--db-file", path]) == 1

    errors = [line for line in capsys.readouterr().err.splitlines() if line.startswith("error:")]
    assert len(errors) == 1 and "not allowed" in errors[0]
    assert _bytes(tmp_path) == before
