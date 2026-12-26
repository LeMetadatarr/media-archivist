"""Record ids that stay, and the other strings that lead to a record.

A canonical id is made from ``signal_hash`` of the signals of a work when its
record is created, and then stays. It looks like a hash and is not one: a record
learns facts, and ``mediavocab`` changes how it normalises a title.
``<db>.aliases.json`` maps each such fingerprint, and each retired id, to the id
of a record. ``<db>.titles.json`` holds the title version of the fingerprints and
the rows that stay in their record.
"""
from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

import mediavocab.text
from mediavocab.models.signals import Signals, compare_signals, merge_signals, signal_hash

from media_archivist._atomic import atomic_write_json, atomic_write_text
from media_archivist.canonicalize import (
    _canonical_path,
    _quarantine_path,
    load_canonical,
    load_quarantine,
)
from media_archivist.entities import _entities_path, load_entities
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.canonical_record import CanonicalRecord, CanonicalSidecar
from media_archivist.storage import (UNREADABLE, BrokenFileError, BusyError, EnvelopeJsonStorage,
                                     check_database, read_sidecar, writing)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

LOG = logging.getLogger("media_archivist.rekey")
_warned: set = set()

# titles as version 1 of mediavocab normalised them
_V1_FEAT = re.compile(r"[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]?", re.IGNORECASE)
_V1_BRACKETED = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")


def _normalise_v1(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = _V1_BRACKETED.sub(" ", _V1_FEAT.sub(" ", text))
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


class AliasFileError(BrokenFileError):
    """``<db>.aliases.json`` is there and cannot be read."""


def _aliases_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".aliases.json")


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _stored_aliases(db_path: str) -> Dict[str, str]:
    """The aliases of the file. A run that writes new records leaves the targets
    for them under ``then``, which counts once the canonical file holds them."""
    path = _aliases_path(db_path)
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        aliases = data["aliases"]
        then, records = data.get("then"), _canonical_path(db_path)
        if then and records.exists() \
                and _text_hash(records.read_text(encoding="utf-8")) == then["records"]:
            aliases = then["aliases"]
        if data["version"] != 1 or not all(isinstance(v, str) for v in aliases.values()):
            raise ValueError("unknown form")
        return dict(aliases)
    except UNREADABLE as error:
        raise AliasFileError(
            f"{path} cannot be read ({error!r}). Repair it, or move it away to build it "
            "again from the records. The new file does not know the ids that were retired."
        ) from error


def _age(record: CanonicalRecord) -> tuple:
    """Where records share a fingerprint, the first in this order gets it."""
    return record.created, record.canonical_id


def fingerprints(db_path: str, records: Dict[str, CanonicalRecord]) -> Dict[str, List[str]]:
    """Fingerprint -> the ids of the records whose signals give it, oldest first.
    A record that a reject made holds the rejected proposal, so it gives none."""
    rejected = rejected_rows(db_path)
    out: Dict[str, List[str]] = {}
    for record in sorted(records.values(), key=_age):
        if rejected.isdisjoint(record.members):
            out.setdefault(signal_hash(record.signals), []).append(record.canonical_id)
    return out


def load_aliases(db_path: str, records: Dict[str, CanonicalRecord],
                 prints: Optional[Dict[str, List[str]]] = None) -> Dict[str, str]:
    """The aliases that lead to a record of *records*: those of the file, and the
    fingerprint of each record that the file does not hold yet. No key is the id
    of a record. An entry whose target is no record goes on through the entry of
    that target, which a stopped run leaves in the file."""
    stored, out = _stored_aliases(db_path), {}
    for key, cid in stored.items():
        passed = {key}
        while cid not in records and cid in stored and cid not in passed:
            passed.add(cid)
            cid = stored[cid]
        if cid in records and key not in records:
            out[key] = cid
    for key, ids in (prints or fingerprints(db_path, records)).items():
        if key not in records:
            out.setdefault(key, ids[0])
    return out


def save_aliases(db_path: str, aliases: Dict[str, str],
                 records: Optional[CanonicalSidecar] = None,
                 then: Optional[Dict[str, str]] = None) -> None:
    """Write *aliases*. With *records*, which the caller writes next, *then* are
    the aliases from the moment that the canonical file holds them."""
    data = {"version": 1, "title_version": title_version(), "aliases": aliases}
    if records is not None:
        data["then"] = {"records": _text_hash(records.model_dump_json(indent=2)), "aliases": then}
    atomic_write_json(str(_aliases_path(db_path)), data, indent=2, sort_keys=True)


def _settle_aliases(db_path: str) -> None:
    """Keep the targets that count, before a writer changes the canonical file."""
    path = _aliases_path(db_path)
    if path.exists() and '"then":' in path.read_text(encoding="utf-8", errors="replace"):
        save_aliases(db_path, _stored_aliases(db_path))


def resolve(canonical_id: Optional[str], records: Dict[str, CanonicalRecord],
            aliases: Dict[str, str]) -> Optional[str]:
    """The id of the record that *canonical_id* names, or ``None``."""
    if canonical_id in records:
        return canonical_id
    target = aliases.get(canonical_id)
    return target if target in records else None


class BackupError(OSError):
    """The copies before a conversion cannot be made."""


def _copied_files(db_path: str) -> Tuple[Path, ...]:
    """The files of a set of copies, the database last."""
    return (_canonical_path(db_path), _quarantine_path(db_path), _entities_path(db_path),
            _aliases_path(db_path), _marker_path(db_path), Path(db_path))


def _due_copies(db_path: str) -> Tuple[str, Dict[Path, Path]]:
    """The end of the names of the copies that the next write makes first, and
    each file to copy with its copy. Empty when none is due.

    A copy of the database marks a whole set, so it is copied last. Without it, a
    set is not whole, and every file is copied again."""
    if not _canonical_path(db_path).exists():
        return "", {}
    version = title_version()
    first = "before-permanent-ids"
    if not _aliases_path(db_path).exists() and not Path(f"{db_path}.{first}.bak").exists():
        end = first
    elif _marker(db_path)["title_version"] < version:
        end = f"before-title-version-{version}"
    else:
        return "", {}
    if Path(f"{db_path}.{end}.bak").exists():
        return "", {}
    return end, {path: Path(f"{path}.{end}.bak") for path in _copied_files(db_path)
                 if path.exists()}


def _copy_before_write(db_path: str) -> None:
    """Make the copies that are due (see :func:`_due_copies`), and remove what a
    killed run left of one."""
    folder = os.path.dirname(db_path) or "."
    try:
        for path in _copied_files(db_path):
            for end in ("before-permanent-ids", "before-title-version-[0-9]*"):
                for half in Path(folder).glob(f"{glob.escape(path.name)}.{end}.bak.tmp.*"):
                    half.unlink(missing_ok=True)
    except OSError as error:
        raise BackupError(f"cannot remove a half copy ({error}). "
                          "The database was not changed.") from error
    end, todo = _due_copies(db_path)
    if not todo:
        return
    # a set is made one time: none of it may be a file that cannot be read
    if Path(db_path).is_file():
        check_database(Path(db_path))
    load_canonical(db_path)
    load_quarantine(db_path)
    load_entities(db_path)
    _stored_aliases(db_path)
    _marker(db_path)
    need, free = sum(path.stat().st_size for path in todo), shutil.disk_usage(folder).free
    if need > free:
        raise BackupError(f"no room to copy {db_path} and the files next to it before the "
                          f"conversion: {need} bytes needed, {free} free. The database was not changed.")
    for source, target in todo.items():
        tmp = None
        try:
            handle, tmp = tempfile.mkstemp(dir=folder, prefix=f"{target.name}.tmp.")
            os.close(handle)
            shutil.copyfile(source, tmp)
            with open(tmp, "rb+") as copy:
                os.fsync(copy.fileno())
            os.replace(tmp, target)
        except OSError as error:
            raise BackupError(f"cannot copy {source} before the conversion ({error}). "
                              "The database was not changed.") from error
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
    LOG.warning("copied %s and the files next to it to *.%s.bak", db_path, end)


def title_version() -> int:
    """The title version of the installed mediavocab."""
    return getattr(mediavocab.text, "NORMALISE_TITLE_VERSION", 1)


def _marker_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".titles.json")


def _journal_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".rekey.json")


def _as_marker(data) -> dict:
    if not (isinstance(data, dict) and isinstance(data.get("title_version"), int)
            and isinstance(data.get("opaque_ids"), list) and isinstance(data.get("held"), dict)
            and isinstance(data.get("linked", []), list)):
        raise ValueError("title_version, opaque_ids or held is missing or of another type")
    return data


def _as_journal(data) -> dict:
    _as_marker(data)
    if not isinstance(data.get("stamps"), dict):
        raise ValueError("no stamps")
    return data


def _marker(db_path: str) -> dict:
    path = _marker_path(db_path)
    if path.exists():
        return read_sidecar(path, _as_marker)
    return {"title_version": 1, "opaque_ids": [], "held": {}}


def held_rows(db_path: str) -> Dict[str, str]:
    """Rows that stay in their record, by row id, with the id of that record."""
    return _marker(db_path).get("held", {})


def linked_rows(db_path: str) -> Dict[str, str]:
    """The held rows that a person linked, with the id of the record."""
    marker = _marker(db_path)
    held = marker.get("held", {})
    return {row: held[row] for row in marker.get("linked", []) if row in held}


def rejected_rows(db_path: str) -> Set[str]:
    """The held rows that a reject placed."""
    return set(held_rows(db_path)) - set(linked_rows(db_path))


def hold(db_path: str, rows: Dict[str, str], *, linked: bool = False) -> None:
    """Keep each row of *rows* in its record: ``canonicalize`` passes it by.
    *linked* marks that a person chose these records."""
    marker = _marker(db_path)
    marker["held"] = {**marker.get("held", {}), **rows}
    others = set(marker.get("linked", [])) - set(rows)
    marker["linked"] = sorted(others | set(rows) if linked else others)
    atomic_write_json(str(_marker_path(db_path)), marker)


def release(db_path: str, rows: Set[str]) -> None:
    """Drop the hold of each row of *rows*."""
    marker = _marker(db_path)
    marker["held"] = {row: cid for row, cid in marker.get("held", {}).items() if row not in rows}
    marker["linked"] = sorted(set(marker.get("linked", [])) - rows)
    atomic_write_json(str(_marker_path(db_path)), marker)


def warn_pending(db_path: str) -> None:
    """Say once that a stopped run left files to finish."""
    if db_path in _warned or not _journal_path(db_path).exists():
        return
    _warned.add(db_path)
    LOG.warning("a run stopped while it wrote the canonical ids, so they can be mixed: run "
                "media-archivist canonicalize --db-file %s", db_path)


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


def _taken_for_one(a: Optional[str], b: Optional[str]) -> bool:
    """An older title version took the texts *a* and *b* for one."""
    def forms(text: str) -> Set[str]:
        out = {_normalise_v1(text)}
        # version 2 kept a leading tag before a bare number: "[PS2] 1917"
        if text.startswith(("(", "[", "{")) and "".join(out).replace(" ", "").isdigit():
            out.add(_normalise_v1(re.sub(r"[\(\)\[\]\{\}]", " ", text)))
        return out
    return bool(forms(a or "") & forms(b or ""))


def joined_by_older_version(record: CanonicalRecord, row: MediaEntry) -> bool:
    """Only an older title version took the title of *row* for the title of *record*."""
    own = record.signals
    if row.title == own.title and row.artist in (None, "", own.artist):
        return False  # the usual row, without the cost of the rest
    if (not _taken_for_one(row.title, own.title)
            or row.artist and not _taken_for_one(row.artist, own.artist)):
        return False
    titled = own.model_copy(update={"title": row.title, "artist": row.artist or own.artist})
    return signal_hash(titled) != signal_hash(own)


def same_but_for_older_version(own: Signals, new: Signals) -> bool:
    """*new* differs from the record signals *own* only in texts that an older
    title version took for one, such as an edition that a provider gives."""
    names = ("title", "artist", "edition", "source_format")
    if not all(_taken_for_one(getattr(own, name), getattr(new, name)) for name in names):
        return False
    return not compare_signals(own, new.model_copy(
        update={name: getattr(own, name) for name in names}))


DECISION_WAIT_S = 30.0  # how long a request of the server waits for that run

_thread_locks: Dict[str, threading.RLock] = {}
_holding = threading.local()


def _lock_folder(folder: str, db_path: str, deadline: Optional[float]) -> Optional[int]:
    """Lock *folder* against other processes, which adds no file. Returns its
    descriptor, or ``None`` on Windows and on a disk that has no such lock."""
    if not fcntl:
        return None
    descriptor = None
    try:
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return descriptor
        except BlockingIOError:
            LOG.warning("waits for another run on %s to finish", db_path)
        if deadline is None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            return descriptor
        while time.monotonic() < deadline:
            time.sleep(0.05)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor
            except BlockingIOError:
                pass
    except OSError as error:
        LOG.debug("no lock on the folder of %s: %s", db_path, error)
        return descriptor
    os.close(descriptor)
    raise BusyError


@contextmanager
def one_at_a_time(db_path: str, wait: Optional[float] = None) -> Iterator[None]:
    """Let one writer of the records of *db_path* run at a time, among the threads
    and the processes. Databases in one folder share the lock. *wait* is in
    seconds: ``None`` waits for ever, and with no time left the call raises at
    once. The same thread can take the lock again."""
    folder = os.path.realpath(os.path.dirname(db_path) or ".")
    held = _holding.__dict__.setdefault("folders", set())
    if folder in held:
        yield
        return
    deadline = None if wait is None else time.monotonic() + wait
    busy = (f"the records of {os.path.basename(db_path)} are busy: a canonicalize run or "
            "other decisions hold them. Try again later.")
    if wait is not None and wait <= 0:
        raise BusyError(busy)
    lock = _thread_locks.setdefault(folder, threading.RLock())
    if not lock.acquire(blocking=False):
        LOG.warning("waits for another run on %s to finish", db_path)
        if not lock.acquire(timeout=-1 if wait is None else wait):
            raise BusyError(busy)
    try:
        try:
            descriptor = _lock_folder(folder, db_path, deadline)
        except BusyError:
            raise BusyError(busy) from None
        held.add(folder)
        try:
            _copy_before_write(db_path)  # every writer of the records comes here
            _settle_aliases(db_path)
            yield
        finally:
            held.discard(folder)
            if descriptor is not None:
                os.close(descriptor)
    finally:
        lock.release()


def finish_pending(db_path: str) -> None:
    """Write what the journal of a stopped run holds."""
    with one_at_a_time(db_path):
        _finish(db_path)


def _finish(db_path: str) -> None:
    path = _journal_path(db_path)
    if not path.exists():
        return
    journal = read_sidecar(path, _as_journal)
    with writing(db_path):
        _write_journal(db_path, journal)
    path.unlink(missing_ok=True)


def _write_journal(db_path: str, journal: dict) -> None:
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
                      {"linked": journal.get("linked", []),
                       **{key: journal[key] for key in ("title_version", "opaque_ids", "held")}})


def rekey(db_path: str, *, dry_run: bool = False) -> Optional[str]:
    """Write the aliases for the installed mediavocab. No id moves.

    It runs when the title version changes or when there is no alias file.
    Returns the line with the counts, or ``None`` when there is nothing to do.
    *dry_run* writes nothing."""
    if dry_run:
        return _rekey(db_path, dry_run)  # reads only, and each file is replaced whole
    with one_at_a_time(db_path):
        return _rekey(db_path, dry_run)


def _rekey(db_path: str, dry_run: bool) -> Optional[str]:
    if not dry_run:
        _finish(db_path)
    old_version = _marker(db_path)["title_version"]
    path = _aliases_path(db_path)
    if not _canonical_path(db_path).exists() or (old_version == title_version()
                                                 and path.exists()):
        return None
    records = load_canonical(db_path).records
    aliases = load_aliases(db_path, records)
    shared = sum(len(ids) > 1 for ids in fingerprints(db_path, records).values())
    line = (f"title version {old_version} -> {title_version()}: records "
            f"{sum(bool(r.members) for r in records.values())}, "
            f"aliases {len(aliases)}, fingerprints that two or more records share {shared}")
    if dry_run:
        end, todo = _due_copies(db_path)
        if todo:
            size = sum(source.stat().st_size for source in todo)
            line += f"; the first write copies {len(todo)} files, {size} bytes, to *.{end}.bak"
        return line
    if not path.exists():
        LOG.warning("%s is built from the records: it does not know the ids that were "
                    "retired before", path)
        LOG.warning("converting %s: an older media-archivist adds second records to a "
                    "converted database. To go back, use the .before-permanent-ids.bak files",
                    db_path)
    # the aliases first: a stop before the version means that this runs again
    save_aliases(db_path, aliases)
    mark(db_path)
    LOG.warning("canonical ids kept, %s", line)
    return line