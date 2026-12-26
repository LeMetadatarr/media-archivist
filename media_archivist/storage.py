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
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from json_database import JsonStorage, JsonStorageXDG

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


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _envelope(text: Optional[str]) -> Dict[str, Any]:
    return json.loads(text) if text else {}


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


class _EnvelopeMixin:
    """Mixin that re-shapes loaded data into the envelope and writes it back."""

    meta: ArchiveMeta
    _base: Optional[str]  # the file as this handle last saw its own rows

    def _post_load(self) -> None:
        """Re-shape the loaded JSON envelope into an entries-only ``dict``."""
        d: Dict[str, Any] = self  # type: ignore[assignment]
        if not d:
            self.meta = ArchiveMeta()
            return
        if "_meta" not in d or "entries" not in d:
            raise ValueError(
                "DB file is not a valid MediaArchive envelope; expected "
                "top-level keys '_meta' and 'entries'"
            )
        arc = MediaArchive.load_dict(dict(d))
        d.clear()
        d.update(arc.entries)
        self.meta = arc.meta

    def load_local(self, path: str) -> None:
        """Load the file, and keep its text as what ``store`` compares with."""
        real = os.path.expanduser(path)
        self._base = _read(real)
        super().load_local(path)  # type: ignore[misc]
        if self._base and _read(real) != self._base:  # written during the load
            self.clear()  # type: ignore[attr-defined]
            self.update(json.loads(self._base))  # type: ignore[attr-defined]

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
            theirs = _read(target) if own else None
            if theirs is not None and theirs != self._base:
                arc = MediaArchive.load_dict(
                    _merged(_envelope(self._base), mine.dump_dict(), _envelope(theirs)))
                arc.recompute_source_mix()
            text = _text(arc.dump_dict())
            atomic_write_text(target, text)
        if own:  # the rows of others are not in this handle, so not in its base
            self._base = text if arc is mine else _text(mine.dump_dict())


class EnvelopeJsonStorage(_EnvelopeMixin, JsonStorage):
    """Explicit-path storage with envelope semantics."""

    def __init__(self, path: str, disable_lock: bool = False) -> None:
        super().__init__(path, disable_lock=disable_lock)
        self._post_load()


class EnvelopeJsonStorageXDG(_EnvelopeMixin, JsonStorageXDG):
    """XDG-managed storage with envelope semantics."""

    def __init__(self, name: Optional[str] = None, *, subfolder: str = "media_archivist",
                 xdg_folder: Optional[str] = None) -> None:
        kwargs: Dict[str, Any] = {"subfolder": subfolder}
        if xdg_folder is not None:
            kwargs["xdg_folder"] = xdg_folder
        super().__init__(name, **kwargs)
        self._post_load()
