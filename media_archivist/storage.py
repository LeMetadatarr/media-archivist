"""Envelope-aware JSON storage.

Wraps :class:`json_database.JsonStorage` (or :class:`JsonStorageXDG`) so that
the on-disk file is the :class:`media_archivist.models.MediaArchive` envelope
(``{"_meta": {...}, "entries": {...}}``), while in-memory the ``dict``
interface still maps URL → entry. The envelope is the only on-disk shape;
empty / missing files are initialised with a fresh :class:`ArchiveMeta`.

Several handles and processes can write one file. ``store`` holds
``<file>.lock`` while it reads the file and writes it, and puts what its own
handle changed onto what the file holds then.
"""
from __future__ import annotations

import errno
import functools
import glob
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

from json_database import JsonStorage, JsonStorageXDG
from json_database.utils import uncomment_json

from media_archivist._atomic import atomic_write_text
from media_archivist.models import MediaArchive
from media_archivist.models.archive import ArchiveMeta

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

LOG = logging.getLogger(__name__)

WRITE_WAIT_S = 30.0  # a writer holds the lock for one read and one write
_GONE = object()
_EMPTIED = "it is empty, and files of its records are next to it"
_held = threading.local()  # the files whose lock this thread holds


class BusyError(RuntimeError):
    """Another writer holds the database longer than the caller waits."""


@contextmanager
def writing(path: str, wait: Optional[float] = None) -> Iterator[None]:
    """One writer of the file *path* at a time, among threads and processes. A
    thread that holds it can take it again, so that the files which go with a
    database can be written under its lock, before ``store``. It waits *wait*
    seconds, :data:`WRITE_WAIT_S` when not given."""
    real = os.path.realpath(path)
    held = _held.__dict__.setdefault("files", set())
    if real in held:
        yield
        return
    try:
        lock = open(real + ".lock", "ab")
    except OSError as error:
        LOG.warning("no lock for %s, run one writer at a time: %s", path, error)
        yield
        return
    with lock:  # closing it frees the lock, and so does the end of the process
        start, said = time.monotonic(), False
        while True:
            try:
                if fcntl:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                    LOG.warning("no lock for %s, run one writer at a time: %s", path, error)
                    break
                waited = time.monotonic() - start
                if waited >= (WRITE_WAIT_S if wait is None else wait):
                    raise BusyError(f"{os.path.basename(path)} is busy: another process is "
                                    "writing it. Nothing was written. Try again.") from None
                if not said and waited >= WRITE_WAIT_S:
                    LOG.warning("%s is being written: waits up to %.0f s", path, wait)
                    said = True
                time.sleep(0.05)
        held.add(real)
        try:
            yield
        finally:
            held.discard(real)


def _data(text: Optional[str]) -> Any:
    """The JSON of a database file, which can have comments; ``{}`` for none."""
    if not text or not text.strip():
        return {}
    try:
        return json.loads(text)
    except ValueError:  # comments, which cost most of a load to take out
        return json.loads(uncomment_json(text))


def _holds(path: Path, text: Optional[str]) -> bool:
    """Whether the file is still the *text* that was read and checked."""
    try:
        return path.read_text(encoding="utf-8") == text
    except (OSError, ValueError):
        return False


def _text(envelope: Dict[str, Any]) -> str:
    return json.dumps(envelope, indent=4, ensure_ascii=False)


def _merged(base: Any, mine: Any, theirs: Any) -> Any:
    """What *mine* changed since *base*, put onto *theirs*. Dicts merge by key;
    where both changed one value, *mine* stays."""
    if mine == base:
        return theirs
    if theirs == base or not (isinstance(mine, dict) and isinstance(theirs, dict)):
        return mine
    base = base if isinstance(base, dict) else {}
    out = {}
    for key in {**theirs, **mine}:
        value = _merged(base.get(key, _GONE), mine.get(key, _GONE), theirs.get(key, _GONE))
        if value is not _GONE:
            out[key] = value
    return out


class BrokenFileError(ValueError):
    """A file of a database is there and cannot be read."""


# what a file that is not what it must be can raise while it is read
UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def _parse_json(parse: Callable[[Any], Any], path: Path) -> Any:
    return parse(json.loads(path.read_text(encoding="utf-8")))


def _can_read(path: Path, read: Callable[[Path], Any]) -> bool:
    try:
        return read(path) is not None
    except UNREADABLE:
        return False


def _broken(path: Path, error: Exception, read: Callable[[Path], Any],
            snapshots: bool = False) -> BrokenFileError:
    """The error for *path*. It names only the copies that *read* can read."""
    name = glob.escape(path.name)
    found = [path.with_name(f"{path.name}.bak"), *path.parent.glob(f"{name}.*.bak")]
    copies = sorted({p.name for p in found if _can_read(p, read)})
    if snapshots and any(_can_read(p, read) for p in path.parent.glob(".snapshots/*.json")):
        copies.append("the snapshots in .snapshots/")
    lines = str(error).splitlines()
    way_out = "Put back a copy of the file" + (
        f": {', '.join(copies)}" if copies else " from your backup")
    if str(error) == _EMPTIED:
        way_out += ", or move it away to start an empty one"
    return BrokenFileError(
        f"{path} cannot be read ({type(error).__name__}: {lines[0][:200] if lines else ''}). "
        f"Nothing was written to it. {way_out}.")


def read_sidecar(path: Path, parse: Callable[[Any], Any]) -> Any:
    """``parse`` of the JSON in *path*; :class:`BrokenFileError` when it cannot be read."""
    read = functools.partial(_parse_json, parse)
    try:
        return read(path)
    except UNREADABLE as error:
        raise _broken(path, error, read) from error


def _had_rows(path: Path) -> bool:
    """Files that only a database with rows has are next to *path*."""
    return (any(path.with_suffix(f".{name}.json").exists()
                for name in ("canonical", "quarantine", "entities", "aliases"))
            or path.with_name(f"{path.name}.bak").exists()
            or any(path.parent.glob(f"{glob.escape(path.name)}.*.bak")))


def _parse_database(path: Path, text: str) -> Optional[MediaArchive]:
    data = _data(text)
    if data == {}:
        if not text.strip() and _had_rows(path):
            raise ValueError(_EMPTIED)
        return None
    if not isinstance(data, dict) or not {"_meta", "entries"} <= set(data):
        raise ValueError("not a media-archivist database: it needs '_meta' and 'entries'")
    return MediaArchive.load_dict(data)


def _load_copy(path: Path) -> Optional[MediaArchive]:
    return _parse_database(path, path.read_text(encoding="utf-8"))


def read_database(path: Path) -> Tuple[Optional[str], Optional[MediaArchive]]:
    """The text of the database file and the envelope in it, ``None`` for a new
    database; :class:`BrokenFileError` when it cannot be read."""
    try:
        text = path.read_text(encoding="utf-8")
        return text, _parse_database(path, text)
    except FileNotFoundError:
        return None, None
    except UNREADABLE as error:
        raise _broken(path, error, _load_copy, snapshots=True) from error


def check_database(path: Path) -> Optional[MediaArchive]:
    """The envelope in *path*, or ``None`` for a new database."""
    return read_database(path)[1]


class _EnvelopeMixin:
    """Mixin that re-shapes loaded data into the envelope and writes it back."""

    meta: ArchiveMeta
    _base: Optional[str]  # the file as this handle last saw its own rows

    def load_local(self, path: str) -> None:
        """Load the envelope as an entries-only ``dict``, and keep the text as
        what ``store`` compares with. A file that cannot be read raises, where
        ``json_database`` would load it as empty."""
        real = Path(os.path.expanduser(path))
        self._base, arc = read_database(real) if real.is_file() else (None, None)
        self.clear()  # type: ignore[attr-defined]
        self.meta = arc.meta if arc else ArchiveMeta()
        if arc:
            self.update(arc.entries)  # type: ignore[attr-defined]

    def store(self, path: Optional[str] = None) -> None:  # type: ignore[override]
        """Write the envelope to disk; keep in-memory shape as URL→entry."""
        d: Dict[str, Any] = self  # type: ignore[assignment]
        target = path or getattr(self, "path", None)
        if not target:
            return
        target = os.path.expanduser(target)
        own = target == os.path.expanduser(self.path)
        # Build the envelope without polluting our own state.
        mine = MediaArchive(meta=self.meta, entries=dict(d))
        mine.recompute_source_mix()
        mine.touch()
        arc = mine
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with writing(target):
            real = Path(target)
            if real.is_file() and not (own and _holds(real, self._base)):
                # never write over what cannot be read
                _, found = read_database(real)
                if own and found:  # an emptied file has no rows of others
                    arc = MediaArchive.load_dict(
                        _merged(_data(self._base), mine.dump_dict(), found.dump_dict()))
                    arc.recompute_source_mix()
            text = _text(arc.dump_dict())
            atomic_write_text(target, text)
        if own:  # the rows of others are not in this handle, so not in its base
            self._base = text if arc is mine else _text(mine.dump_dict())


class EnvelopeJsonStorage(_EnvelopeMixin, JsonStorage):
    """Explicit-path storage with envelope semantics."""

    def __init__(self, path: str, disable_lock: bool = False) -> None:
        super().__init__(path, disable_lock=disable_lock)


class EnvelopeJsonStorageXDG(_EnvelopeMixin, JsonStorageXDG):
    """XDG-managed storage with envelope semantics."""

    def __init__(self, name: Optional[str] = None, *, subfolder: str = "media_archivist",
                 xdg_folder: Optional[str] = None) -> None:
        kwargs: Dict[str, Any] = {"subfolder": subfolder}
        if xdg_folder is not None:
            kwargs["xdg_folder"] = xdg_folder
        super().__init__(name, **kwargs)
