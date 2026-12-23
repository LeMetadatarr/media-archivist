"""Compute the canonical ids again when the title version of mediavocab changes.

A canonical id is ``signal_hash`` of the signals of a work, and that hash depends
on how mediavocab normalises a title. ``<db>.titles.json`` holds the version of
the stored ids; no file means version 1. The new content of each file goes to a
journal, ``<db>.rekey.json``, before the first file changes, so that a run that
stops is finished by the next one.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from functools import reduce
from pathlib import Path
from typing import Dict, List, Optional

import mediavocab.text
from mediavocab.models.signals import Signals, merge_signals, signal_hash

from media_archivist._atomic import atomic_write_json, atomic_write_text
from media_archivist.canonicalize import (
    _build_row_id_index,
    _canonical_path,
    _quarantine_path,
    load_canonical,
    load_quarantine,
    signals_from_entry,
)
from media_archivist.entities import _entities_path, load_entities
from media_archivist.index import Index
from media_archivist.models.canonical_record import CanonicalRecord
from media_archivist.storage import EnvelopeJsonStorage

LOG = logging.getLogger("media_archivist.rekey")

# title version 1 of mediavocab, to know which stored ids are hashes of a title
_V1_FEAT = re.compile(r"[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]?", re.IGNORECASE)
_V1_BRACKETED = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")


def _normalise_v1(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = _V1_BRACKETED.sub(" ", _V1_FEAT.sub(" ", text))
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def hash_v1(s: Signals) -> str:
    """``signal_hash`` as title version 1 gives it."""
    parts = [
        _normalise_v1(s.title or ""),
        _normalise_v1(s.artist or ""),
        str(s.year) if s.year is not None else "",
        (s.country or "").upper(),
        f"{round(s.runtime):d}" if s.runtime is not None else "",
        s.medium.value if s.medium else "",
        (s.language or "").lower(),
        f"S{s.season}" if s.season is not None else "",
        f"E{s.episode}" if s.episode is not None else "",
        s.variant_kind.value if s.variant_kind else "",
        (s.edition or "").lower(),
        (s.region or "").upper(),
        (s.source_format or "").lower(),
        (s.fanedit_subtype or "").lower(),
    ]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def title_version() -> int:
    """The title version of the installed mediavocab."""
    return getattr(mediavocab.text, "NORMALISE_TITLE_VERSION", 1)


def _marker_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".titles.json")


def _journal_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".rekey.json")


def _marker(db_path: str) -> dict:
    path = _marker_path(db_path)
    if path.exists():
        return json.loads(path.read_text())
    return {"title_version": 1, "opaque_ids": []}


def note_opaque(db_path: str, canonical_id: str, signals: Signals) -> None:
    """Remember an id that a person made and that is no hash of its signals.
    Under title version 1 the hash itself shows this, so nothing is written."""
    marker = _marker(db_path)
    if marker["title_version"] != 1 and canonical_id != signal_hash(signals):
        marker["opaque_ids"] = sorted({*marker["opaque_ids"], canonical_id})
        atomic_write_json(str(_marker_path(db_path)), marker)


def mark(db_path: str) -> None:
    """Store the title version of the ids. Version 1 needs no file."""
    marker = _marker(db_path)
    if marker["title_version"] != title_version():
        marker["title_version"] = title_version()
        atomic_write_json(str(_marker_path(db_path)), marker)


def _merge(canonical_id: str, records: List[CanonicalRecord]) -> CanonicalRecord:
    """One record that holds all of *records*."""
    out = records[0].model_copy(deep=True, update={"canonical_id": canonical_id})
    for other in records[1:]:
        out.signals = merge_signals(out.signals, other.signals)
        out.external_ids = out.external_ids.merge(other.external_ids)
        out.members += [m for m in other.members if m not in out.members]
        out.variants += [v for v in other.variants if v not in out.variants]
        for role, ids in other.relations.items():
            for entity_id in ids:
                out.add_relation(role, entity_id)
        for hit in other.provider_log:
            out.log_hit(hit)
        out.created = min(out.created, other.created)
        out.last_updated = max(out.last_updated, other.last_updated)
    return out


def _split(record: CanonicalRecord, rows: Dict[str, Signals],
           old_version: int) -> Dict[str, CanonicalRecord]:
    """The records that *record* becomes, by new id; the first holds its own signals.

    Rows that only the old normalisation took for one title get a record each.
    A row with another title was linked by a person, so it stays."""
    main_id = signal_hash(record.signals)
    main = record.model_copy(deep=True, update={"canonical_id": main_id, "members": []})
    parts = {main_id: main}
    own = record.signals
    for member in record.members:
        row, signals = rows.get(member), own
        if (old_version == 1 and row is not None
                and _normalise_v1(row.title or "") == _normalise_v1(own.title or "")
                and (not row.artist
                     or _normalise_v1(row.artist) == _normalise_v1(own.artist or ""))):
            signals = own.model_copy(update={"title": row.title,
                                             "artist": row.artist or own.artist})
        new_id = signal_hash(signals)
        part = parts.get(new_id)
        if part is None:
            part = parts[new_id] = CanonicalRecord(
                canonical_id=new_id, signals=signals,
                created=record.created, last_updated=record.last_updated)
        part.members.append(member)
    if record.members and not main.members and not (main.provider_log or main.relations):
        del parts[main_id]
    return parts


def _plan(db_path: str, old_version: int) -> tuple[dict, str]:
    """The journal of the change, and the line with the counts."""
    canonical = load_canonical(db_path)
    quarantine = load_quarantine(db_path)
    entities = load_entities(db_path)
    opaque = set(_marker(db_path)["opaque_ids"])
    rows = {entry.id: signals_from_entry(entry) for entry in Index(db_path).view()}

    def derived(canonical_id: str, signals: Signals) -> bool:
        if old_version == 1:  # a rejected record has a salted id, which stays
            return canonical_id in (hash_v1(signals), signal_hash(signals))
        return canonical_id not in opaque

    pieces: Dict[str, List[CanonicalRecord]] = {}  # new id -> what goes into it
    moved: Dict[str, List[str]] = {}  # old id -> new ids, the main one first
    homes: Dict[tuple, str] = {}  # (row id, old id) -> new id
    for old_id, record in canonical.records.items():
        parts = (_split(record, rows, old_version)
                 if derived(old_id, record.signals) else {old_id: record})
        moved[old_id] = list(parts)
        for new_id, part in parts.items():
            pieces.setdefault(new_id, []).append(part)
            homes.update({(member, old_id): new_id for member in part.members})
    before = len(canonical.records)
    canonical.records = {new_id: _merge(new_id, records) for new_id, records in pieces.items()}
    changed = sum(new != [old] or len(pieces[old]) > 1 for old, new in moved.items())

    for entry in quarantine.entries.values():
        old_id, signals = entry.candidate_canonical_id, entry.proposed_signals
        if old_id and signals and derived(old_id, signals):
            entry.candidate_canonical_id = signal_hash(signals)
        elif old_id in moved:
            entry.candidate_canonical_id = moved[old_id][0]
    for entity in entities.entities.values():
        entity.works = list(dict.fromkeys(
            moved[work][0] if work in moved else work for work in entity.works))

    db = EnvelopeJsonStorage(db_path)
    stamps = {}
    for row_id, url in _build_row_id_index(db).items():
        old_id = (db[url].get("_meta") or {}).get("canonical_id")
        if old_id in moved:
            new_id = homes.get((row_id, old_id), moved[old_id][0])
            if new_id != old_id:
                stamps[url] = [old_id, new_id]

    journal = {
        "title_version": title_version(),
        "opaque_ids": sorted(old for old, record_ids in moved.items()
                             if record_ids == [old] and old != signal_hash(
                                 canonical.records[old].signals)),
        "stamps": stamps,
    }
    for name, path, sidecar in (("canonical", _canonical_path(db_path), canonical),
                                ("quarantine", _quarantine_path(db_path), quarantine),
                                ("entities", _entities_path(db_path), entities)):
        if path.exists():
            journal[name] = sidecar.model_dump(mode="json")
    line = (f"title version {old_version} -> {title_version()}: records before {before}, "
            f"after {len(canonical.records)}, changed {changed}")
    return journal, line


def finish_pending(db_path: str) -> None:
    """Write what the journal of a stopped run holds."""
    path = _journal_path(db_path)
    if not path.exists():
        return
    journal = json.loads(path.read_text())
    for name, target in (("entities", _entities_path(db_path)),
                         ("canonical", _canonical_path(db_path)),
                         ("quarantine", _quarantine_path(db_path))):
        if name in journal:
            atomic_write_text(str(target), json.dumps(journal[name], indent=2,
                                                      ensure_ascii=False))
    db = EnvelopeJsonStorage(db_path)
    stale = [(url, new) for url, (old, new) in journal["stamps"].items()
             if url in db and (db[url].get("_meta") or {}).get("canonical_id") == old]
    for url, new_id in stale:
        db[url] = {**db[url], "_meta": {**db[url]["_meta"], "canonical_id": new_id}}
    if stale:
        db.store()
    atomic_write_json(str(_marker_path(db_path)),
                      {"title_version": journal["title_version"],
                       "opaque_ids": journal["opaque_ids"]})
    path.unlink()


def rekey(db_path: str, *, dry_run: bool = False) -> Optional[str]:
    """Move the stored ids to the title version of the installed mediavocab.

    Returns the line with the counts, or ``None`` when there is nothing to do.
    *dry_run* writes nothing."""
    if not dry_run:
        finish_pending(db_path)
    old_version = _marker(db_path)["title_version"]
    stored = [p for p in (_canonical_path(db_path), _quarantine_path(db_path),
                          _entities_path(db_path)) if p.exists()]
    if old_version == title_version() or not stored:
        return None
    journal, line = _plan(db_path, old_version)
    if dry_run:
        return line
    # the files as they are, kept before the first change
    for path in [Path(db_path), *stored]:
        atomic_write_text(f"{path}.before-title-v{title_version()}.bak",
                          path.read_text(encoding="utf-8"))
    atomic_write_json(str(_journal_path(db_path)), journal)
    finish_pending(db_path)
    LOG.warning("canonical ids computed again, %s", line)
    return line
