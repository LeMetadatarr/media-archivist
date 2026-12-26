"""The one way this package writes a whole file.

The content goes into a temporary file in the same folder and then replaces the
destination with :func:`os.replace`, so a reader sees the old file or the new
one, never a part of either. A file keeps its mode, access list and extended
attributes, a new file follows the umask, and a symbolic link stays a link to
the file that gets the content.
"""
from __future__ import annotations

import errno
import json
import os
import secrets
import shutil
import stat
from typing import Any, Union


def _open(path: str, content: Union[str, bytes], how: str, encoding: str, mode: int = 0o666):
    def opener(name, flags):
        return os.open(name, flags, mode)  # the umask applies

    if isinstance(content, bytes):
        return open(path, how + "b", opener=opener)
    return open(path, how, encoding=encoding, opener=opener)


def _sync_folder(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as error:
        # some network disks cannot flush a folder; the file is in place
        if error.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


def atomic_write_text(path: str, text: Union[str, bytes], *, encoding: str = "utf-8",
                      follow_links: bool = True, sync: bool = True,
                      new_mode: int = 0o666) -> None:
    """Atomically write *text* (or bytes) to *path*.

    Missing parent folders are created. A pipe or a device takes the content
    itself. With ``follow_links=False`` a symbolic link is replaced, and the
    file that it names stays. ``sync=False`` skips the flush to disk, for a file
    that can be made again: a power loss can then leave it empty. *new_mode* is
    the mode of a file that was not there.
    """
    path = os.path.expanduser(path)
    if follow_links:
        if os.path.exists(path) and not os.path.isfile(path):
            with _open(path, text, "w", encoding) as f:
                f.write(text)
            return
        path = os.path.realpath(path)
    target_dir = os.path.dirname(path) or "."
    if not os.path.isdir(target_dir):
        os.makedirs(target_dir, exist_ok=True)
    try:
        old = os.lstat(path).st_mode
    except FileNotFoundError:
        old = None
    keep = old is not None and stat.S_ISREG(old)

    # a short name of its own: the destination can use all the bytes of a name
    tmp = os.path.join(target_dir, f".{secrets.token_hex(8)}.tmp")
    try:
        with _open(tmp, text, "x", encoding, 0o600 if keep else new_mode) as f:
            if keep:
                try:
                    shutil.copystat(path, tmp)  # before the content is in it
                except OSError:
                    # some disks refuse modes: then there is none to lose
                    if stat.S_IMODE(os.stat(tmp).st_mode) != stat.S_IMODE(old):
                        os.chmod(tmp, stat.S_IMODE(old))
            f.write(text)
            f.flush()
            if keep:
                os.utime(tmp)  # copystat took the time of the old content
            if sync:
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if sync and os.name == "posix":  # Windows cannot open a folder
            _sync_folder(target_dir)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_write_json(path: str, payload: Any, *, indent: int = 4,
                      sort_keys: bool = False) -> None:
    """Atomically write *payload* to *path* as UTF-8 JSON.

    Serializes to a string *before* touching the destination, so a payload
    containing an unserializable object raises before ``<path>`` is affected
    and no temp file is left behind. Uses ``ensure_ascii=False`` and the given
    ``indent`` to keep output byte-stable for unchanged data.
    """
    text = json.dumps(payload, indent=indent, ensure_ascii=False, sort_keys=sort_keys)
    atomic_write_text(path, text)
