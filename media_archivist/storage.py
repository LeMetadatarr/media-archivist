"""Envelope-aware JSON storage.

Wraps :class:`json_database.JsonStorage` (or :class:`JsonStorageXDG`) so that
the on-disk file is the :class:`media_archivist.models.MediaArchive` envelope
(``{"_meta": {...}, "entries": {...}}``), while in-memory the ``dict``
interface still maps URL → entry. The envelope is the only on-disk shape;
empty / missing files are initialised with a fresh :class:`ArchiveMeta`.
"""
from __future__ import annotations

import functools
import glob
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from json_database import JsonStorage, JsonStorageXDG
from json_database.utils import uncomment_json

from media_archivist._atomic import atomic_write_json
from media_archivist.models import MediaArchive
from media_archivist.models.archive import ArchiveMeta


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
    return BrokenFileError(
        f"{path} cannot be read ({type(error).__name__}: {lines[0][:200] if lines else ''}). "
        "Nothing was written to it. Put back a copy of the file"
        + (f": {', '.join(copies)}." if copies else " from your backup."))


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


def _envelope(path: Path) -> Optional[MediaArchive]:
    text = path.read_text(encoding="utf-8")
    data = json.loads(uncomment_json(text)) if text.strip() else {}
    if data == {}:
        if not text.strip() and _had_rows(path):
            raise ValueError("it is empty, and files of its records are next to it")
        return None
    if not isinstance(data, dict) or not {"_meta", "entries"} <= set(data):
        raise ValueError("not a media-archivist database: it needs '_meta' and 'entries'")
    return MediaArchive.load_dict(data)


def check_database(path: Path) -> Optional[MediaArchive]:
    """The envelope in *path*, or ``None`` for a new database."""
    try:
        return _envelope(path)
    except UNREADABLE as error:
        raise _broken(path, error, _envelope, snapshots=True) from error


def _state(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


class _EnvelopeMixin:
    """Mixin that re-shapes loaded data into the envelope and writes it back."""

    meta: ArchiveMeta
    _seen: Optional[Tuple[int, int, int]]  # the file as this handle last read or wrote it

    def load_local(self, path: str) -> None:
        """Load the envelope as an entries-only ``dict``. A file that cannot be
        read raises, where ``json_database`` would load it as empty."""
        real = Path(os.path.expanduser(path))
        self._seen = _state(real)
        arc = check_database(real) if real.is_file() else None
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
        # Build the envelope without polluting our own state.
        arc = MediaArchive(meta=self.meta, entries=dict(d))
        arc.recompute_source_mix()
        arc.touch()
        real = Path(os.path.expanduser(target))
        own = real == Path(os.path.expanduser(self.path))
        # never write over what cannot be read
        if real.is_file() and not (own and _state(real) == self._seen):
            check_database(real)
        atomic_write_json(str(real), arc.dump_dict(), indent=4)
        if own:
            self._seen = _state(real)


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
