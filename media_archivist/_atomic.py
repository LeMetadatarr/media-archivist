"""The one way this package writes a whole file.

The content goes into a temporary file in the same folder, is flushed to disk
and then replaces the destination with :func:`os.replace`. A crash leaves the
old file or the new one, never a part of either. The file keeps the mode it had,
a new file follows the umask, and a symbolic link stays a link to the file that
gets the content.
"""
from __future__ import annotations

import json
import os
import secrets
import stat
from typing import Any, Union


def _open(path: str, content: Union[str, bytes], how: str, encoding: str):
    if isinstance(content, bytes):
        return open(path, how + "b")
    return open(path, how, encoding=encoding)


def atomic_write_text(path: str, text: Union[str, bytes], *, encoding: str = "utf-8",
                      follow_links: bool = True) -> None:
    """Atomically write *text* (or bytes) to *path*.

    Missing parent folders are created. A pipe or a device takes the content
    itself. With ``follow_links=False`` a symbolic link is replaced, and the
    file that it names stays.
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

    tmp = os.path.join(target_dir, f"{os.path.basename(path)}.tmp.{secrets.token_hex(4)}")
    try:
        with _open(tmp, text, "x", encoding) as f:
            if old is not None and stat.S_ISREG(old):
                os.chmod(tmp, stat.S_IMODE(old))  # before the content is in it
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if os.name == "posix":  # Windows cannot open a folder
            dir_fd = os.open(target_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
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
