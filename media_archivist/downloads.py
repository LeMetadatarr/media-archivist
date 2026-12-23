# SPDX-License-Identifier: Apache-2.0
"""Downloads on request: one queue per app, one worker lane, yt-dlp as a program.

Every download is a row of the ``downloads`` table in the working index
(see :mod:`media_archivist.indexdb`), so the queue and the history outlive
a restart; a download that was running when the server stopped is queued
again on the next start. The lane is separate from the scheduler that runs
index refreshes, so a download never waits behind one.

The lane starts at most ``download_concurrency`` downloads at once (a
setting, 1 by default); each start takes its turn in the YouTube client's
request spacing (:mod:`media_archivist.ytclient`), shared with every other
YouTube request of the process. It takes the apps in turn: after a
download of one app, the next app (by name) that has something queued goes
first, so a long queue from one app does not hold up another. Plays take
no turn, so they never delay a start. While the ``download`` kind of
:mod:`media_archivist.backoff` is paused, nothing starts and queued
records say what they wait for; a download that meets the bot check part
way through goes back to the queue, and fails once it has met it on
:data:`MAX_ATTEMPTS` runs. A run cut short by a stop or a restart is not a
bot check and is not counted against that limit.

yt-dlp runs as a subprocess so a cancel can stop it, into a staging folder
inside the target folder; only a run that exits cleanly and leaves a video
file there is ``completed``, and only then are its files moved into place.
A cancelled, failed or interrupted run leaves nothing behind. A file is
never replaced: each is created at its name or not at all, so one that
appears there at any moment, as one already in the target folder, makes
the download's files all take the first free `` (2)``, `` (3)`` ... after
the video's name. Hashing and placing hold no lock a cancel needs.
The SHA-256 of each placed file is recorded, and forgetting a download with
its files removes only those still holding that content and listed by no
other download.

Target folders are confined to the download roots: the folders listed in
``MEDIA_ARCHIVIST_DOWNLOAD_ROOTS`` (separated by ``os.pathsep``), or the
server's download folder when the variable is unset. A request names its
folder as an absolute ``target_dir``, or as a ``dest`` relative to one root
(``root``, the root's position in that list), which suits a client that
reaches the same folders under other paths; every record gives its folder
and files relative to their root too. A path is compared after resolving
symbolic links, at queue time and again when the download starts.

A download's ``tool`` is ``yt-dlp`` (the default: a video or any format, as
described above) or ``tutubo``: the audio, caption files and the
video's details for a dataset, see :mod:`media_archivist.tutubofetch`.
Each tool waits for its own pauses: ``yt-dlp`` downloads for the
``download`` kind, ``tutubo`` downloads also for ``details`` and for
tutubo's shared pause file.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Any, Dict, Iterable, List, Optional, Tuple

from media_archivist import streams, tutubofetch, ytclient, ytmeta
from media_archivist.backoff import Backoff
from media_archivist.indexdb import utcnow
from media_archivist.settings import Settings

LOG = logging.getLogger("media_archivist.downloads")

ENV_ROOTS = "MEDIA_ARCHIVIST_DOWNLOAD_ROOTS"
KIND = "download"
STATUSES = ("queued", "running", "completed", "failed", "cancelled")
ACTIVE = ("queued", "running")
FINISHED = ("completed", "failed", "cancelled")
MAX_QUEUED_PER_APP = 1000
MAX_BATCH = MAX_QUEUED_PER_APP
MAX_DEST = 1024
TOOLS = ("yt-dlp", "tutubo")
MAX_ATTEMPTS = 5
MAX_SUBTITLE_LANGS = 20
STAGING_PREFIX = ".archivist-dl-"
TERMINATE_GRACE_S = 5.0
IDLE_POLL_S = 30.0
_PROGRESS_WRITE_S = 1.0
_YOUTUBE_KEY = re.compile(r"^youtube:([0-9A-Za-z_-]{11})$")
_LANG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,19}$")
_PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp")


class DownloadRequestError(ValueError):
    """The request cannot be queued as given (HTTP 400)."""


class UnknownDownload(KeyError):
    """No download or entry by that id (HTTP 404)."""


class QueueFull(RuntimeError):
    """The app already has :data:`MAX_QUEUED_PER_APP` downloads queued (HTTP 429)."""


class ToolMissing(RuntimeError):
    """yt-dlp is not installed (HTTP 503)."""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def download_roots() -> List[Path]:
    """The folders downloads may be written under, symbolic links resolved."""
    raw = [p for p in os.environ.get(ENV_ROOTS, "").split(os.pathsep) if p.strip()]
    if not raw:
        raw = [str(streams.default_download_dir())]
    return [Path(os.path.realpath(os.path.expanduser(p.strip()))) for p in raw]


def confine(target_dir: Optional[str]) -> Path:
    """``target_dir`` resolved, when it lies inside a download root; else ``ValueError``.

    Without ``target_dir`` the first root is used.
    """
    roots = download_roots()
    if target_dir is None:
        return roots[0]
    if not isinstance(target_dir, str) or not target_dir.strip() or "\x00" in target_dir:
        raise DownloadRequestError("target_dir must be a folder path")
    expanded = os.path.expanduser(target_dir.strip())
    if not os.path.isabs(expanded):
        raise DownloadRequestError("target_dir must be an absolute path")
    path = Path(os.path.realpath(expanded))
    if any(path == root or root in path.parents for root in roots):
        _refuse_staging(path, roots)
        return path
    raise DownloadRequestError("target_dir must be inside one of the download roots: "
                               + ", ".join(str(r) for r in roots))


def _refuse_staging(folder: Path, roots: List[Path]) -> None:
    """Refuse a resolved folder that lies in a staging folder below any root holding it.

    A staging folder belongs to the download that made it and is removed with
    everything in it, so no download may be placed there, by name or by link.
    """
    for root in roots:
        if folder == root or root in folder.parents:
            if any(part.startswith((STAGING_PREFIX, tutubofetch.STAGING_PREFIX))
                   for part in folder.relative_to(root).parts):
                raise DownloadRequestError("the folder must not be or lie in a staging folder")


def _clean_dest(dest: str) -> str:
    """``dest`` as a relative folder path that stays below its root; else ``DownloadRequestError``."""
    if not isinstance(dest, str) or not dest.strip() or len(dest) > MAX_DEST:
        raise DownloadRequestError(f"dest must be a relative folder path of 1 to {MAX_DEST} characters")
    if any(ord(c) < 32 or c in "\\\x7f" for c in dest):
        raise DownloadRequestError("dest must not hold control characters or backslashes")
    if dest.startswith("/") or os.path.isabs(dest) or dest.startswith("~"):
        raise DownloadRequestError("dest must be relative to the root")
    parts = dest.rstrip("/").split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise DownloadRequestError("dest must not hold empty, '.' or '..' parts")
        if part.startswith((STAGING_PREFIX, tutubofetch.STAGING_PREFIX)):
            raise DownloadRequestError("dest must not name a staging folder")
    return "/".join(parts)


def resolve_target(target_dir: Optional[str] = None, root: Optional[int] = None,
                   dest: Optional[str] = None) -> Tuple[Path, Path]:
    """``(folder, root)`` of a request, both resolved; ``DownloadRequestError`` when it is not allowed.

    ``target_dir`` is an absolute folder inside any root; ``root`` and
    ``dest`` name a root by position and a folder below it. With neither,
    the first root.
    """
    if target_dir is not None and (root is not None or dest is not None):
        raise DownloadRequestError("give target_dir, or root and dest, not both")
    roots = download_roots()
    if target_dir is not None:
        folder = confine(target_dir)
        return folder, root_of(folder, roots)
    if root is None:
        root = 0
    if isinstance(root, bool) or not isinstance(root, int) or not 0 <= root < len(roots):
        raise DownloadRequestError(f"root must be a whole number from 0 to {len(roots) - 1}")
    base = roots[root]
    if dest is None:
        return base, base
    folder = Path(os.path.realpath(base / _clean_dest(dest)))
    if base not in folder.parents:
        raise DownloadRequestError("dest must stay inside its root")
    _refuse_staging(folder, roots)
    return folder, base


def root_of(folder: Path, roots: Optional[List[Path]] = None) -> Optional[Path]:
    """The innermost download root that holds ``folder``, or ``None``."""
    inside = [r for r in (roots or download_roots()) if folder == r or r in folder.parents]
    return max(inside, key=lambda r: len(r.parts)) if inside else None


def _relative(path: Optional[str], root: Optional[str]) -> Optional[str]:
    if not path or not root:
        return None
    rel = os.path.relpath(path, root)
    return None if rel == ".." or rel.startswith("../") else rel


def _inside(path: Path, folder: Path) -> bool:
    real = Path(os.path.realpath(path))
    return Path(os.path.realpath(folder)) in real.parents


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _info_file(video: Path, files: List[Path], video_id: Optional[str] = None) -> Path:
    """The info JSON written for ``video``: its own name, else the first file with that suffix that describes the video.

    A file under another name is taken only when it is a video's info with
    ``video_id`` as its id; without an id there is no such file.
    """
    exact = video.with_name(video.stem + ".info.json")
    if exact in files:
        return exact
    if isinstance(video_id, str):
        for path in files:
            if not path.name.endswith(".info.json"):
                continue
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(info, dict) and info.get("id") == video_id and info.get("_type", "video") == "video":
                return path
    return exact


def _numbered(files: List[Path], video: Path, n: int) -> List[str]:
    """The names ``files`` take as the ``n``-th choice: their own, then `` (2)``, `` (3)`` ..."""
    stem = video.stem
    names = []
    for path in files:
        name = path.name
        if n > 1:
            if name.startswith(stem):
                name = f"{stem} ({n}){name[len(stem):]}"
            else:
                name = f"{path.stem} ({n}){path.suffix}"
        names.append(name)
    return names


def _link_into_place(src: Path, dest: Path) -> None:
    """Make ``dest`` hold ``src``'s bytes without ever replacing a file.

    ``FileExistsError`` when something is at ``dest``, however it got there.
    """
    try:
        os.link(src, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            shutil.copyfileobj(f, out)
    except BaseException:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise


def _place(files: List[Path], target: Path, video: Path) -> List[Path]:
    """Move ``files`` into ``target`` under the first free numbering; returns where they went.

    Each file is created at its name with link-or-fail semantics, so a file
    that appears at one of the names at any time is never overwritten: the
    whole set then starts over with the next number.
    """
    for n in range(1, 10_000):
        placed: List[Path] = []
        try:
            for src, name in zip(files, _numbered(files, video, n)):
                dest = target / name
                _link_into_place(src, dest)
                placed.append(dest)
        except FileExistsError:
            for dest in placed:
                dest.unlink(missing_ok=True)
            continue
        except BaseException:
            for dest in placed:
                dest.unlink(missing_ok=True)
            raise
        for src in files:
            src.unlink(missing_ok=True)
        return placed
    raise OSError(f"no free name for {video.name} in {target}")


def _clean_subtitles(subtitles: Optional[Iterable[str]]) -> List[str]:
    if subtitles is None:
        return []
    langs = list(subtitles)
    if len(langs) > MAX_SUBTITLE_LANGS:
        raise DownloadRequestError(f"at most {MAX_SUBTITLE_LANGS} subtitle languages")
    for lang in langs:
        if not isinstance(lang, str) or not _LANG.match(lang):
            raise DownloadRequestError(f"not a subtitle language code: {lang!r}")
    return list(dict.fromkeys(langs))


def _clean_kinds(kinds: Optional[Iterable[str]]) -> Optional[List[str]]:
    """The caption kinds asked for, or ``None`` for the default (manual and automatic together)."""
    if kinds is None:
        return None
    kinds = list(kinds)
    for kind in kinds:
        if kind not in streams.CAPTION_KINDS:
            raise DownloadRequestError(f"not a caption kind: {kind!r}; expected one of "
                                       + ", ".join(streams.CAPTION_KINDS))
    if not kinds:
        raise DownloadRequestError("subtitles_kinds must name at least one kind")
    return list(dict.fromkeys(kinds))


def _clean_format(fmt: Optional[str]) -> Optional[str]:
    if fmt is None:
        return None
    fmt = fmt.strip() if isinstance(fmt, str) else ""
    if not fmt or len(fmt) > 200 or any(c in fmt for c in "\r\n\x00"):
        raise DownloadRequestError("format must be a yt-dlp format selector of 1 to 200 characters")
    return fmt


def _record(row, waiting: Dict[str, Optional[Dict[str, str]]],
            roots: Optional[List[Path]] = None) -> Dict[str, Any]:
    progress = row["progress"]
    tool = row["tool"]
    files = json.loads(row["files"] or "[]")
    root_dir = row["root_dir"]
    if root_dir is None:
        found = root_of(Path(row["target_dir"]), roots)
        root_dir = str(found) if found is not None else None
    roots = roots if roots is not None else download_roots()
    root_index = next((i for i, r in enumerate(roots) if str(r) == root_dir), None)
    fetched = json.loads(row["fetch_record"] or "null")
    record = {
        "id": row["id"],
        "app": row["app"],
        "tool": tool,
        "entry": row["entry_key"] or row["entry_id"],
        "entry_id": row["entry_id"],
        "title": row["title"],
        "status": row["status"],
        "progress": None if progress is None else int(progress),
        "bytes": row["bytes"],
        "target_dir": row["target_dir"],
        "root": root_index,
        "root_dir": root_dir,
        "dest": _relative(row["target_dir"], root_dir),
        "filename": row["filename_template"],
        "format": row["format"],
        "subtitles": json.loads(row["subtitles"] or "[]"),
        "subtitles_kinds": json.loads(row["subtitles_kinds"] or "null") or streams.DEFAULT_CAPTION_KINDS,
        "keep_info_json": bool(row["keep_info_json"]),
        "files": files,
        "paths": [_relative(f, root_dir) for f in files],
        "info_json": row["info_json"],
        "captions": json.loads(row["captions"] or "[]"),
        "created": row["created_at"],
        "started": row["started_at"],
        "finished": row["finished_at"],
        "error": row["error"],
        "error_kind": row["error_kind"],
        "attempts": row["attempts"],
        "waiting_for": waiting.get(tool) if row["status"] == "queued" else None,
    }
    record.update({"fetch": None, "complete": None, "incomplete": None, "file_details": None})
    if tool == "tutubo":
        options = json.loads(row["fetch_options"] or "{}")
        record["fetch"] = {"audio": options.get("audio"), "captions": options.get("captions"),
                           "caption_kinds": options.get("kinds"),
                           "caption_formats": options.get("formats")}
        if fetched is not None:
            record.update({
                "complete": fetched.get("complete"),
                "incomplete": fetched.get("incomplete"),
                "file_details": [{**item, "path": _relative(os.path.join(row["target_dir"], item["path"]),
                                                            root_dir)}
                                 for item in tutubofetch.latest_files(fetched)],
            })
    return record


class Downloads:
    """The download queue of one working index and the lane that works it."""

    def __init__(self, index, *, backoff: Optional[Backoff] = None,
                 settings: Optional[Settings] = None) -> None:
        self.index = index
        self.db_path = str(index.json_path)
        self.backoff = backoff or Backoff(index)
        self.settings = settings or Settings(index)
        self._cond = threading.Condition()
        self._jobs: Dict[str, threading.Thread] = {}
        self._procs: Dict[str, subprocess.Popen] = {}
        self._cancelled: set = set()
        self._last_app: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._stopping = False

    # -- queue -----------------------------------------------------------

    def queue(self, app: str, entry: str, **options: Any) -> Tuple[Dict[str, Any], bool]:
        """Queue a download; returns ``(record, created)``.

        ``options`` are those of :meth:`prepare`. An identical request (same
        entry, same folder, same tool) still queued or running is returned
        instead of a new one, with ``created`` false.
        """
        records = self.queue_many(app, [entry], **options)
        return records[0]

    def queue_many(self, app: str, entries: List[str], **options: Any) -> List[Tuple[Dict[str, Any], bool]]:
        """Queue one download per entry with the same options; all or none.

        Nothing is queued when any entry is unknown or not allowed, or when
        the downloads it adds would take the app past
        :data:`MAX_QUEUED_PER_APP` queued ones.
        """
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_BATCH:
            raise DownloadRequestError(f"entries must hold 1 to {MAX_BATCH} entries")
        prepared = self.prepare(**options)
        out = []
        lookup: Dict[str, Any] = {}
        with self.index.write() as conn:
            queued = conn.execute("SELECT COUNT(*) FROM downloads WHERE app = ? AND status = 'queued'",
                                  (app,)).fetchone()[0]
            for entry in entries:
                row, created = self._insert(conn, app, entry, prepared, lookup)
                if created:
                    queued += 1
                    if queued > MAX_QUEUED_PER_APP:
                        raise QueueFull(f"{app} would have more than {MAX_QUEUED_PER_APP} downloads queued")
                out.append((row, created))
        if any(created for _, created in out):
            with self._cond:
                self._cond.notify_all()
        waiting = self._waiting()
        roots = download_roots()
        return [(_record(row, waiting, roots), created) for row, created in out]

    def prepare(self, *, tool: str = "yt-dlp", target_dir: Optional[str] = None,
                root: Optional[int] = None, dest: Optional[str] = None,
                filename: Optional[str] = None, format: Optional[str] = None,
                subtitles: Optional[Iterable[str]] = None,
                subtitles_kinds: Optional[Iterable[str]] = None,
                keep_info_json: bool = False, audio: Optional[bool] = None,
                captions: Optional[bool] = None, caption_kinds: Optional[Iterable[str]] = None,
                caption_formats: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """The checked form of a request's options; ``DownloadRequestError`` or ``ToolMissing`` otherwise.

        ``tool`` is ``yt-dlp`` (``filename``, ``format``, ``subtitles``,
        ``subtitles_kinds``, ``keep_info_json``) or ``tutubo`` (``audio``,
        ``captions``, ``caption_kinds``, ``caption_formats``); an option of
        the other tool is refused.
        """
        if tool not in TOOLS:
            raise DownloadRequestError(f"tool must be one of {', '.join(TOOLS)}")
        out: Dict[str, Any] = {"tool": tool}
        if tool == "yt-dlp":
            if any(v is not None for v in (audio, captions, caption_kinds, caption_formats)):
                raise DownloadRequestError("audio, captions, caption_kinds and caption_formats need tool tutubo")
            try:
                streams.output_template(filename)
            except ValueError as e:
                raise DownloadRequestError(str(e)) from None
            out.update(filename=filename, format=_clean_format(format),
                       subtitles=_clean_subtitles(subtitles), subtitles_kinds=_clean_kinds(subtitles_kinds),
                       keep_info_json=bool(keep_info_json), fetch=None)
        else:
            if filename is not None or format is not None or subtitles is not None \
                    or subtitles_kinds is not None or keep_info_json:
                raise DownloadRequestError("filename, format, subtitles, subtitles_kinds and keep_info_json "
                                           "need tool yt-dlp")
            for name, value in (("audio", audio), ("captions", captions)):
                if value is not None and not isinstance(value, bool):
                    raise DownloadRequestError(f"{name} must be true or false")
            try:
                kinds = tutubofetch.clean_names(caption_kinds, tutubofetch.CAPTION_KINDS, "caption_kinds",
                                                tutubofetch.DEFAULT_CAPTION_KINDS)
                formats = tutubofetch.clean_names(caption_formats, tutubofetch.CAPTION_FORMATS,
                                                  "caption_formats", tutubofetch.DEFAULT_CAPTION_FORMATS)
            except ValueError as e:
                raise DownloadRequestError(str(e)) from None
            fetch = tutubofetch.request(True if audio is None else audio,
                                        True if captions is None else captions, kinds, formats)
            if not fetch["audio"] and not fetch["captions"]:
                raise DownloadRequestError("audio and captions cannot both be false")
            out.update(filename=None, format=None, subtitles=[], subtitles_kinds=None,
                       keep_info_json=False, fetch=fetch)
        out["target"], out["root"] = resolve_target(target_dir, root, dest)
        if tool == "yt-dlp" and streams.ytdlp_command() is None:
            raise ToolMissing("yt-dlp is not available on this server; downloads are disabled")
        if tool == "tutubo" and tutubofetch.command() is None:
            raise ToolMissing("tutubo's fetch program cannot run on this server (tutubo or yt-dlp missing, "
                              f"or {tutubofetch.ENV_COMMAND} is not a program)")
        return out

    def _insert(self, conn, app: str, entry: str, p: Dict[str, Any], lookup: Dict[str, Any]):
        """``(row, created)`` for one entry, inside the caller's write transaction."""
        entry_id, key, _ = self._resolve_entry(conn, entry, lookup)
        if p["tool"] == "tutubo" and tutubofetch.video_id_of(key) is None:
            raise DownloadRequestError(f"tool tutubo downloads YouTube videos only, not {entry!r}")
        target = str(p["target"])
        existing = conn.execute(
            "SELECT * FROM downloads WHERE entry_id = ? AND target_dir = ? AND tool = ?"
            " AND status IN ('queued', 'running') ORDER BY seq LIMIT 1",
            (entry_id, target, p["tool"])).fetchone()
        if existing is not None:
            return existing, False
        title = self._title(entry_id, lookup)
        now = utcnow()
        download_id = "dl_" + uuid.uuid4().hex
        kinds = p["subtitles_kinds"]
        conn.execute(
            "INSERT INTO downloads (id, seq, app, entry_id, entry_key, title, target_dir,"
            " filename_template, format, subtitles, subtitles_kinds, keep_info_json, status,"
            " created_at, updated_at, tool, root_dir, fetch_options)"
            " VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM downloads), ?, ?, ?, ?, ?,"
            " ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)",
            (download_id, app, entry_id, key, title, target, p["filename"], p["format"],
             json.dumps(p["subtitles"]), None if kinds is None else json.dumps(kinds),
             int(p["keep_info_json"]), now, now, p["tool"],
             None if p["root"] is None else str(p["root"]),
             None if p["fetch"] is None else json.dumps(p["fetch"])))
        return conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone(), True

    def _resolve_entry(self, conn, entry: str, lookup: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str]:
        """``(entry_id, key, url)`` of an entry id or key; a YouTube key is indexed first.

        ``lookup`` keeps the JSON database's reader between calls of one request.
        """
        if not isinstance(entry, str):
            raise DownloadRequestError("an entry is an id or a key such as youtube:<videoId>")
        entry = entry.strip()
        row = conn.execute("SELECT entry_id, key, url FROM entries_meta WHERE entry_id = ? OR key = ?",
                           (entry, entry)).fetchone()
        if row is not None:
            return row["entry_id"], row["key"], row["url"]
        from media_archivist.models.canonical import stable_id
        from media_archivist.models.raw import Source

        m = _YOUTUBE_KEY.match(entry)
        if m:
            url = f"https://www.youtube.com/watch?v={m[1]}"
            entry_id, key = stable_id(Source.YOUTUBE, url), entry
        else:
            reader = self._reader(lookup)
            known = reader.get(entry) if reader is not None else None
            if known is None:
                raise UnknownDownload(f"unknown entry {entry!r}")
            video_id = (known.raw or {}).get("videoId")
            url = known.url
            entry_id = known.id
            key = (f"youtube:{video_id}" if known.source is Source.YOUTUBE and isinstance(video_id, str)
                   else f"{known.source.value}:{url}")
        conn.execute("INSERT OR IGNORE INTO entries_meta (entry_id, key, url, first_seen)"
                     " VALUES (?, ?, ?, ?)", (entry_id, key, url, utcnow()))
        return entry_id, key, url

    def _reader(self, lookup: Optional[Dict[str, Any]] = None):
        """The JSON database's reader, kept in ``lookup``; ``None`` when there is no database."""
        if not Path(self.db_path).is_file():
            return None
        if lookup is not None and "reader" in lookup:
            return lookup["reader"]
        from media_archivist.index import Index

        reader = Index(self.db_path)
        if lookup is not None:
            lookup["reader"] = reader
        return reader

    def _title(self, entry_id: str, lookup: Optional[Dict[str, Any]] = None) -> Optional[str]:
        try:
            reader = self._reader(lookup)
            if reader is None:
                return None
            entry = reader.get(entry_id)
        except Exception:
            LOG.exception("cannot read the title of %s", entry_id)
            return None
        return entry.title if entry is not None else None

    # -- reading ---------------------------------------------------------

    def blocked_until(self, tool: str) -> Tuple[Optional[float], Optional[str]]:
        """``(until, reason)`` while downloads of ``tool`` may not start, else ``(None, None)``."""
        until = self.backoff.blocked_until(KIND) or 0.0
        reason = "bot check"
        if tool == "tutubo":
            until = max(until, self.backoff.blocked_until("details") or 0.0)
            shared, why = tutubofetch.shared_pause()
            if shared and shared > until:
                until, reason = shared, why
        return (until, reason) if until else (None, None)

    def _waiting(self) -> Dict[str, Optional[Dict[str, str]]]:
        out: Dict[str, Optional[Dict[str, str]]] = {}
        for tool in TOOLS:
            until, reason = self.blocked_until(tool)
            out[tool] = {"reason": reason, "until": _iso(until)} if until else None
        return out

    def pauses(self) -> Dict[str, Dict[str, Any]]:
        """Each tool's pause as ``{"paused", "retry_at", "reason"}``."""
        return {tool: {"paused": w is not None, "retry_at": w["until"] if w else None,
                       "reason": w["reason"] if w else None}
                for tool, w in self._waiting().items()}

    def get(self, download_id: str) -> Dict[str, Any]:
        row = self.index.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
        if row is None:
            raise UnknownDownload(f"unknown download {download_id!r}")
        return _record(row, self._waiting())

    def list(self, *, app: Optional[str] = None, statuses: Optional[Iterable[str]] = None,
             limit: int = 100, cursor: Optional[str] = None) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Newest first; ``app=None`` is every app. Returns ``(records, next_cursor)``."""
        where, params = [], []
        if app is not None:
            where.append("app = ?")
            params.append(app)
        if statuses:
            statuses = list(statuses)
            unknown = [s for s in statuses if s not in STATUSES]
            if unknown:
                raise DownloadRequestError(f"unknown status {unknown[0]!r}; expected one of "
                                           + ", ".join(STATUSES))
            where.append(f"status IN ({', '.join('?' * len(statuses))})")
            params += statuses
        if cursor is not None:
            try:
                where.append("seq < ?")
                params.append(int(cursor))
            except ValueError:
                raise DownloadRequestError("cursor is not one this server gave") from None
        sql = "SELECT * FROM downloads"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self.index.execute(sql + " ORDER BY seq DESC LIMIT ?", (*params, limit + 1)).fetchall()
        waiting = self._waiting()
        roots = download_roots()
        records = [_record(r, waiting, roots) for r in rows[:limit]]
        next_cursor = str(rows[limit - 1]["seq"]) if len(rows) > limit else None
        return records, next_cursor

    # -- cancel and forget -----------------------------------------------

    def cancel(self, download_id: str, *, delete_files: bool = False) -> Dict[str, Any]:
        """Cancel a queued or running download, or remove a finished one from the history.

        Removing a finished one with ``delete_files`` deletes the files it
        placed, and only those still inside its target folder, still holding
        what was downloaded and listed by no other download; the rest are
        reported in ``kept_files`` with the reason.
        """
        with self._cond:
            with self.index.write() as conn:
                row = conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
                if row is None:
                    raise UnknownDownload(f"unknown download {download_id!r}")
                if row["status"] in ACTIVE:
                    now = utcnow()
                    conn.execute("UPDATE downloads SET status = 'cancelled', finished_at = ?,"
                                 " updated_at = ? WHERE id = ?", (now, now, download_id))
                    row = conn.execute("SELECT * FROM downloads WHERE id = ?",
                                       (download_id,)).fetchone()
                    removed = False
                else:
                    conn.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
                    removed = True
                    others = {r["value"] for r in conn.execute(
                        "SELECT j.value FROM downloads, json_each(downloads.files) AS j")}
            if not removed:
                if download_id in self._jobs:
                    self._cancelled.add(download_id)
                else:
                    self._drop_fetch_staging(row)
                proc = self._procs.get(download_id)
                if proc is not None:
                    _terminate(proc)
                return _record(row, {})
        deleted, kept = [], []
        if delete_files:
            folder = Path(row["target_dir"])
            digests = json.loads(row["file_digests"] or "{}")
            for name in json.loads(row["files"] or "[]"):
                path = Path(name)
                if path.is_symlink():
                    reason = "a symbolic link, not the downloaded file"
                elif not path.exists():
                    reason = "no longer there"
                elif not path.is_file():
                    reason = "no longer a regular file"
                elif not _inside(path, folder):
                    reason = "outside the download's folder"
                elif name in others:
                    reason = "listed by another download"
                elif name not in digests:
                    reason = "no record of what was downloaded"
                elif _sha256(path) != digests[name]:
                    reason = "changed since it was downloaded"
                else:
                    path.unlink()
                    deleted.append(name)
                    continue
                kept.append({"path": name, "reason": reason})
        return {"id": download_id, "removed": True, "deleted_files": deleted, "kept_files": kept}

    def _drop_fetch_staging(self, row) -> None:
        """Remove what a queued ``tutubo`` download kept for its next run, when its folder is still inside a root."""
        video_id = tutubofetch.video_id_of(row["entry_key"])
        if row["tool"] == "tutubo" and video_id is not None:
            try:
                target = confine(row["target_dir"])
            except DownloadRequestError:
                return
            try:
                self.recover(target, video_id)
            except tutubofetch.Conflict:
                pass
            staging = target / (tutubofetch.STAGING_PREFIX + video_id)
            if staging.is_symlink():
                staging.unlink()
            else:
                shutil.rmtree(staging, ignore_errors=True)

    # -- placements of tool tutubo -----------------------------------------

    def _placement_key(self, target: Path, video_id: str) -> Optional[str]:
        row = self.index.execute("SELECT key FROM download_placements WHERE target_dir = ? AND video_id = ?",
                                 (str(target), video_id)).fetchone()
        return row["key"] if row else None

    def _new_placement_key(self, target: Path, video_id: str) -> str:
        key = tutubofetch.new_key()
        with self.index.write() as conn:
            conn.execute("INSERT OR REPLACE INTO download_placements (target_dir, video_id, key)"
                         " VALUES (?, ?, ?)", (str(target), video_id, key))
        return key

    def _forget_placement_key(self, target: Path, video_id: str) -> None:
        with self.index.write() as conn:
            conn.execute("DELETE FROM download_placements WHERE target_dir = ? AND video_id = ?",
                         (str(target), video_id))

    def _release_placement_key(self, target: Path, video_id: str) -> None:
        """Drop the placement's key unless its journal is still there for :meth:`recover`."""
        journal = tutubofetch.journal_path(target, video_id)
        if not journal.exists() and not journal.is_symlink():
            self._forget_placement_key(target, video_id)

    def recover(self, target: Path, video_id: str) -> None:
        """Finish or undo a placement of ``video_id`` in ``target`` that a crash interrupted.

        Only a journal sealed with the key this server keeps for that folder and
        video is acted on; any other journal is a :class:`tutubofetch.Conflict`.
        """
        target = Path(os.path.realpath(target))
        tutubofetch.recover(target, video_id, self._placement_key(target, video_id))
        self._forget_placement_key(target, video_id)

    # -- the lane --------------------------------------------------------

    def start(self) -> None:
        """Start the lane (once); downloads interrupted by a stop are queued again."""
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._recover()
            self._thread = threading.Thread(target=self._loop, name="downloads", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        """Stop the lane; running downloads are stopped and queued again."""
        with self._cond:
            self._stopping = True
            for proc in list(self._procs.values()):
                _terminate(proc)
            self._cond.notify_all()
            jobs = list(self._jobs.values())
            thread = self._thread
        deadline = time.monotonic() + timeout
        for t in jobs + ([thread] if thread else []):
            t.join(max(0.0, deadline - time.monotonic()))

    def wake(self) -> None:
        """Look at the queue now, for after a pause was ended by hand."""
        with self._cond:
            self._cond.notify_all()

    def idle(self) -> bool:
        """No download running and none that could start now."""
        with self._cond:
            if self._jobs:
                return False
        return not self._startable()[0]

    def _startable(self) -> Tuple[List[str], Optional[float]]:
        """The tools with a queued download that may start now, and the wait for the others."""
        allowed, waits = [], []
        for (tool,) in self.index.execute("SELECT DISTINCT tool FROM downloads WHERE status = 'queued'"):
            until, _ = self.blocked_until(tool)
            if until:
                waits.append(max(0.01, until - self.backoff.clock()))
            else:
                allowed.append(tool)
        return allowed, (min(waits) if waits else None)

    def _recover(self) -> None:
        with self.index.write() as conn:
            rows = [r for r in conn.execute("SELECT id, target_dir FROM downloads"
                                            " WHERE status = 'running'").fetchall()
                    if r["id"] not in self._jobs]
            now = utcnow()
            conn.executemany("UPDATE downloads SET status = 'queued', progress = NULL, bytes = NULL,"
                             " started_at = NULL, updated_at = ? WHERE id = ?",
                             [(now, r["id"]) for r in rows])
        for row in rows:
            shutil.rmtree(Path(row["target_dir"]) / (STAGING_PREFIX + row["id"]), ignore_errors=True)

    def _loop(self) -> None:
        with self._cond:
            while not self._stopping:
                try:
                    delay = self._start_next()
                except Exception:
                    LOG.exception("download lane: cannot start the next download")
                    delay = IDLE_POLL_S
                if delay != 0:
                    self._cond.wait(IDLE_POLL_S if delay is None else min(delay, IDLE_POLL_S))

    def _start_next(self) -> Optional[float]:
        """Start one download if one may start; returns how long to wait (0: try again)."""
        if len(self._jobs) >= int(self.settings.get("download_concurrency")):
            return None
        allowed, wait = self._startable()
        if not allowed:
            return wait
        delay = ytclient.CLIENT.gate.try_start()
        if delay > 0:
            return delay
        row = self._claim_next(allowed)
        if row is None:
            return None
        self._last_app = row["app"]
        self._cancelled.discard(row["id"])
        job = threading.Thread(target=self._run, args=(row,), name=f"download-{row['id']}",
                               daemon=True)
        self._jobs[row["id"]] = job
        job.start()
        return 0

    def _claim_next(self, tools: List[str]):
        marks = ", ".join("?" for _ in tools)
        with self.index.write() as conn:
            firsts = conn.execute("SELECT app, MIN(seq) AS first FROM downloads"
                                  f" WHERE status = 'queued' AND tool IN ({marks})"
                                  " GROUP BY app ORDER BY first", tools).fetchall()
            if not firsts:
                return None
            apps = sorted(r["app"] for r in firsts)
            if self._last_app is None:
                app = firsts[0]["app"]
            else:
                app = next((a for a in apps if a > self._last_app), apps[0])
            row = conn.execute("SELECT * FROM downloads WHERE app = ? AND status = 'queued'"
                               f" AND tool IN ({marks}) ORDER BY seq LIMIT 1", (app, *tools)).fetchone()
            now = utcnow()
            conn.execute("UPDATE downloads SET status = 'running', started_at = ?, finished_at = NULL,"
                         " attempts = attempts + 1, progress = 0, bytes = NULL, error = NULL,"
                         " error_kind = NULL, updated_at = ? WHERE id = ?", (now, now, row["id"]))
            return conn.execute("SELECT * FROM downloads WHERE id = ?", (row["id"],)).fetchone()

    def _run(self, row) -> None:
        download_id = row["id"]
        try:
            self._download(row)
        except Exception as e:
            LOG.exception("download %s failed", download_id)
            self._finish(download_id, status="failed", error=str(e) or type(e).__name__,
                         error_kind="tool")
        finally:
            with self._cond:
                self._jobs.pop(download_id, None)
                self._procs.pop(download_id, None)
                self._cond.notify_all()

    def _download(self, row) -> None:
        if row["tool"] == "tutubo":
            self._fetch(row)
            return
        download_id = row["id"]
        try:
            target = confine(row["target_dir"])
        except DownloadRequestError as e:
            self._finish(download_id, status="failed", error=str(e), error_kind="permanent")
            return
        command = streams.ytdlp_command()
        if command is None:
            self._finish(download_id, status="failed", error_kind="tool",
                         error="yt-dlp is not available on this server")
            return
        url = self.index.execute("SELECT url FROM entries_meta WHERE entry_id = ?",
                                 (row["entry_id"],)).fetchone()
        url = url["url"] if url is not None else None
        if not url:
            self._finish(download_id, status="failed", error_kind="permanent",
                         error=f"entry {row['entry_id']} has no address")
            return
        staging = target / (STAGING_PREFIX + download_id)
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        argv = command + streams.download_argv(
            url, str(staging), filename=row["filename_template"], format=row["format"],
            subtitles=json.loads(row["subtitles"] or "[]"),
            subtitles_kinds=json.loads(row["subtitles_kinds"] or "null"),
            info_json=bool(row["keep_info_json"]),
            ip_family=self.settings.get("youtube_ip_family"))
        try:
            returncode, done, tail, _ = self._execute(download_id, argv)
            with self._cond:
                if download_id in self._cancelled:
                    self._cancelled.discard(download_id)
                    return
                if self._stopping and returncode != 0:
                    self._requeue(download_id)
                    return
            self._settle(row, target, staging, returncode, done, tail)
            with self._cond:
                self._cancelled.discard(download_id)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _execute(self, download_id: str, argv: List[str], *, parse=streams.parse_download_line,
                 env: Optional[Dict[str, str]] = None):
        """Run ``argv``; ``(returncode, done, tail, events)``, ``returncode`` ``None`` when it never started."""
        with self._cond:
            if download_id in self._cancelled or self._stopping:
                return None, None, [], []
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace",
                                    start_new_session=True, env=env)
            self._procs[download_id] = proc
        done = None
        events: deque = deque(maxlen=50)
        tail: deque = deque(maxlen=40)
        last_write = 0.0
        shown = (-1, None)
        assert proc.stdout is not None
        for line in proc.stdout:
            parsed = parse(line)
            if parsed is None:
                if line.strip():
                    tail.append(line.rstrip())
                continue
            if "done" in parsed:
                done = parsed["done"]
                continue
            if "event" in parsed:
                events.append(parsed["event"])
                continue
            progress = parsed["progress"]
            percent = progress["percent"]
            now = time.monotonic()
            value = (int(percent) if percent is not None else shown[0], progress["downloaded"])
            if value != shown and now - last_write >= _PROGRESS_WRITE_S:
                self._progress(download_id, *value)
                shown, last_write = value, now
        return proc.wait(), done, list(tail), list(events)

    # -- downloads for datasets (tool tutubo) -------------------------------

    def _fetch(self, row) -> None:
        download_id = row["id"]
        try:
            target = confine(row["target_dir"])
        except DownloadRequestError as e:
            self._finish(download_id, status="failed", error=str(e), error_kind="permanent")
            return
        video_id = tutubofetch.video_id_of(row["entry_key"])
        if video_id is None:
            self._finish(download_id, status="failed", error_kind="permanent",
                         error=f"entry {row['entry_id']} is not a YouTube video")
            return
        req = json.loads(row["fetch_options"] or "{}")
        try:
            self.recover(target, video_id)
        except tutubofetch.Conflict as e:
            self._finish(download_id, status="failed", error_kind="conflict", error=str(e)[:2000])
            return
        record = tutubofetch.already_complete(target, video_id, req)
        if record is not None:
            staging = target / (tutubofetch.STAGING_PREFIX + video_id)
            if staging.is_symlink():
                staging.unlink()
            self._complete_fetch(download_id, target, video_id, record, None,
                                 staging if staging.is_dir() else None)
            return
        command = tutubofetch.command()
        if command is None:
            self._finish(download_id, status="failed", error_kind="tool",
                         error="tutubo's fetch program cannot run on this server")
            return
        staging = target / (tutubofetch.STAGING_PREFIX + video_id)
        if staging.is_symlink() or (staging.exists() and not staging.is_dir()):
            staging.unlink()
        staging.mkdir(parents=True, exist_ok=True)
        argv = command + tutubofetch.argv(
            video_id, staging, req, gap=self.settings.get("youtube_request_spacing"),
            family=self.settings.get("youtube_ip_family"))
        started = self.backoff.clock()
        keep = False
        try:
            returncode, _, tail, events = self._execute(
                download_id, argv, parse=tutubofetch.parse_line, env=tutubofetch.child_env())
            with self._cond:
                if download_id in self._cancelled:
                    self._cancelled.discard(download_id)
                    return
                if self._stopping and returncode != 0:
                    self._requeue(download_id)
                    keep = True
                    return
            keep = self._settle_fetch(row, target, staging, video_id, req, returncode, tail, events,
                                      started)
            with self._cond:
                self._cancelled.discard(download_id)
        finally:
            if not keep:
                shutil.rmtree(staging, ignore_errors=True)

    def _bot_check(self, download_id: str, kind: str, staging: Path) -> bool:
        """Pause ``kind`` and queue the download again, or fail it on its last attempt; true when it waits."""
        wait = self.backoff.mark_blocked(kind)
        LOG.warning("download %s met the bot check; %s requests pause for %ds", download_id, kind, int(wait))
        met = self._count_bot_check(download_id)
        if met >= MAX_ATTEMPTS:
            self._finish(download_id, status="failed", error_kind="bot",
                         error=f"met the bot check on {met} runs", staging=staging)
            return False
        self._requeue(download_id)
        return True

    def _settle_fetch(self, row, target: Path, staging: Path, video_id: str, req: Dict[str, Any],
                      returncode, tail: List[str], events: List[Dict[str, Any]], started: float) -> bool:
        """Record how a run of the fetch program ended; true when its staging folder stays for the next run."""
        download_id = row["id"]
        if returncode == tutubofetch.EXIT_PAUSED:
            paused = next((e for e in reversed(events) if e.get("event") == "paused"), {})
            kind = paused.get("kind") if paused.get("kind") in tutubofetch.PAUSE_KINDS else KIND
            return self._bot_check(download_id, kind, staging)
        final = next((e for e in reversed(events)
                      if e.get("event") in ("done", "skip", "skipped", "error")
                      and e.get("video_id") == video_id), None)
        if returncode in (0, 1) and final is not None and final.get("meta"):
            try:
                try:
                    meta, files = tutubofetch.read_meta(staging, video_id, req)
                    placement = tutubofetch.place(staging, target, video_id, files,
                                                  self._new_placement_key(target, video_id))
                    try:
                        missing = tutubofetch.incomplete(meta, placement)
                        complete = returncode == 0 and meta.get("complete") is True and not missing
                        record = tutubofetch.write_record(target, video_id, req, complete, missing, placement,
                                                          meta.get("tools"))
                    except BaseException:
                        placement.undo()
                        raise
                except tutubofetch.ToolOutputError as e:
                    self._finish(download_id, status="failed", error_kind="tool", error=str(e), staging=staging)
                    return False
                except tutubofetch.Conflict as e:
                    self._finish(download_id, status="failed", error_kind="conflict", error=str(e)[:2000],
                                 staging=staging)
                    return False
                if final["event"] == "done":
                    self.backoff.mark_clear(KIND, started_at=started)
                    self.backoff.mark_clear("details", started_at=started)
                title = meta.get("title") if isinstance(meta.get("title"), str) else None
                def keep() -> None:
                    try:
                        placement.keep()
                    except OSError as e:
                        LOG.warning("could not drop the replaced files of %s: %s", video_id, e)
                    self._release_placement_key(target, video_id)

                try:
                    completed = self._complete_fetch(download_id, target, video_id, record, title, staging, keep)
                except BaseException:
                    placement.undo()
                    raise
                if not completed:
                    placement.undo()
                return False
            finally:
                self._release_placement_key(target, video_id)
        if returncode == 1:
            text = (final or {}).get("error") or "\n".join(tail) or "the fetch program failed"
            kind = ytmeta.failure_kind(RuntimeError(text))
            if kind == "bot":
                return self._bot_check(download_id, KIND, staging)
            self._finish(download_id, status="failed", error_kind=kind, error=str(text)[:2000],
                         staging=staging)
            return False
        error = (f"the fetch program finished without a record of {video_id}" if returncode == 0
                 else (tail[-1] if tail else f"the fetch program exited with status {returncode}"))
        self._finish(download_id, status="failed", error_kind="tool", error=error[:2000], staging=staging)
        return False

    def _complete_fetch(self, download_id: str, target: Path, video_id: str, record: Dict[str, Any],
                        title: Optional[str], staging: Optional[Path] = None,
                        cleanup: Optional[Callable[[], None]] = None) -> bool:
        """Record the download as completed with ``record``'s files; false when it was cancelled meanwhile."""
        latest = tutubofetch.latest_files(record)
        files = [str(target / item["path"]) for item in latest]
        digests = {str(target / item["path"]): item["sha256"] for item in latest}
        record_file = tutubofetch.record_path(target, video_id)
        files.append(str(record_file))
        digests[str(record_file)] = tutubofetch.sha256(record_file)
        size = sum(item.get("bytes") or 0 for item in latest)
        return self._finish(download_id, status="completed", files=files, digests=digests, title=title,
                            size=size, fetch_record=record, staging=staging, cleanup=cleanup)

    def _progress(self, download_id: str, percent: int, downloaded: Optional[float]) -> None:
        with self.index.write() as conn:
            conn.execute("UPDATE downloads SET progress = MAX(COALESCE(progress, 0), ?),"
                         " bytes = COALESCE(?, bytes), updated_at = ?"
                         " WHERE id = ? AND status = 'running'",
                         (max(0, min(99, percent)), None if downloaded is None else int(downloaded),
                          utcnow(), download_id))

    def _settle(self, row, target: Path, staging: Path, returncode, done, tail) -> None:
        download_id = row["id"]
        if returncode != 0:
            text = "\n".join(tail) or f"yt-dlp exited with status {returncode}"
            kind = ytmeta.failure_kind(RuntimeError(text))
            if kind == "bot":
                wait = self.backoff.mark_blocked(KIND)
                LOG.warning("download %s met the bot check; downloads pause for %ds",
                            download_id, int(wait))
                met = self._count_bot_check(download_id)
                if met >= MAX_ATTEMPTS:
                    self._finish(download_id, status="failed", error_kind="bot",
                                 error=f"met the bot check on {met} runs", staging=staging)
                else:
                    self._requeue(download_id)
                return
            errors = [ln for ln in tail if ln.startswith("ERROR")]
            self._finish(download_id, status="failed", error_kind=kind,
                         error=(errors[-1] if errors else text.splitlines()[-1])[:2000],
                         staging=staging)
            return
        video = self._video_file(staging, done)
        if video is None:
            self._finish(download_id, status="failed", error_kind="tool",
                         error="yt-dlp finished without producing a video file",
                         staging=staging)
            return
        files = [video] + sorted(p for p in staging.iterdir()
                                 if p != video and p.is_file() and not p.name.endswith(_PARTIAL_SUFFIXES))
        video_id = done.get("id")
        info_file = _info_file(video, files, video_id)
        files, captions = self._captions(row, video, files, video_id)
        digests_of = {path: _sha256(path) for path in files}
        placed_paths = _place(files, target, video)
        placed = [str(p) for p in placed_paths]
        digests = {str(dest): digests_of[src] for src, dest in zip(files, placed_paths)}
        moved = {src: str(dest) for src, dest in zip(files, placed_paths)}
        info_json = moved.get(info_file)
        captions = [{**c, "file": moved[c["file"]]} for c in captions]
        self.backoff.mark_clear(KIND)
        title = done.get("title") if isinstance(done.get("title"), str) else None
        size = sum(p.stat().st_size for p in placed_paths)
        if not self._finish(download_id, status="completed", files=placed, digests=digests,
                            title=title, size=size, info_json=info_json, captions=captions):
            for dest in placed_paths:
                dest.unlink(missing_ok=True)

    @staticmethod
    def _captions(row, video: Path, files: List[Path], video_id: Optional[str] = None):
        """``(files to place, captions)``: caption files described, the unwanted ones left out.

        The info JSON yt-dlp wrote beside the video says what each caption
        file is. It is placed only when the request asked to keep it. When
        the request named caption kinds, a file the info JSON cannot account
        for as one of them is not placed; with the default, every file is
        placed and one it cannot account for is described with a null kind.
        """
        info_file = _info_file(video, files, video_id)
        try:
            info = json.loads(info_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        asked = json.loads(row["subtitles_kinds"] or "null")
        kinds = asked or streams.DEFAULT_CAPTION_KINDS
        prefix = video.stem + "."
        names = {}
        for path in files[1:]:
            ext = path.suffix.lstrip(".").lower()
            if ext in streams.SUBTITLE_EXTS and path.name.startswith(prefix):
                names[path] = path.name[len(prefix):-len(path.suffix)]
        tracks = streams.classify_captions(
            info, names.values(), manual="manual" in kinds,
            automatic="automatic" in kinds or "automatic_original" in kinds)
        described: Dict[Path, Optional[Dict[str, Any]]] = {}
        for path, track in names.items():
            meta = tracks.get(track)
            if meta is not None:
                described[path] = {**meta, "track": track}
            elif not asked:
                described[path] = {"kind": None, "language": track, "is_translation": None,
                                   "track": track}
            else:
                described[path] = None
        dropped = {p for p, m in described.items() if m is None}
        if asked and "automatic" not in kinds:
            # only the recogniser's original track; where YouTube lists it twice, the "-orig" one
            best: Dict[Tuple[str, str], Path] = {}
            for path, meta in described.items():
                if meta is None:
                    continue
                if meta["kind"] == "automatic" and meta["is_translation"] is not False:
                    dropped.add(path)
                    continue
                key = (meta["language"], meta["kind"])
                if key not in best or meta["track"].endswith("-orig"):
                    best[key] = path
            dropped |= {p for p, m in described.items()
                        if m and p not in dropped and best[(m["language"], m["kind"])] != p}
        if not row["keep_info_json"]:
            dropped.update(p for p in files if p.name.endswith(".info.json"))
        kept = [p for p in files if p not in dropped]
        captions = [{"file": p, "language": m["language"], "kind": m["kind"],
                     "is_translation": m["is_translation"]}
                    for p, m in described.items() if m and p not in dropped]
        return kept, captions

    @staticmethod
    def _video_file(staging: Path, done) -> Optional[Path]:
        if not isinstance(done, dict) or not isinstance(done.get("filepath"), str):
            return None
        path = Path(done["filepath"])
        if not path.is_absolute():
            path = staging / path
        if path.parent.resolve() != staging.resolve() or not path.is_file() or path.is_symlink():
            return None
        if path.name.endswith(_PARTIAL_SUFFIXES) or path.suffix.lstrip(".").lower() in streams.SUBTITLE_EXTS:
            return None
        if path.stat().st_size == 0:
            return None
        return path

    def _count_bot_check(self, download_id: str) -> int:
        """Count one bot check against a download; returns how many it has met."""
        with self.index.write() as conn:
            conn.execute("UPDATE downloads SET bot_attempts = bot_attempts + 1 WHERE id = ?",
                         (download_id,))
            return conn.execute("SELECT bot_attempts FROM downloads WHERE id = ?",
                                (download_id,)).fetchone()[0]

    def _requeue(self, download_id: str) -> None:
        with self.index.write() as conn:
            conn.execute("UPDATE downloads SET status = 'queued', progress = NULL, bytes = NULL,"
                         " started_at = NULL, updated_at = ? WHERE id = ? AND status = 'running'",
                         (utcnow(), download_id))

    def _finish(self, download_id: str, *, status: str, error: Optional[str] = None,
                error_kind: Optional[str] = None, files: Optional[List[str]] = None,
                digests: Optional[Dict[str, str]] = None, title: Optional[str] = None,
                size: Optional[int] = None, info_json: Optional[str] = None,
                captions: Optional[List[Dict[str, Any]]] = None,
                staging: Optional[Path] = None,
                fetch_record: Optional[Dict[str, Any]] = None,
                cleanup: Optional[Callable[[], None]] = None) -> bool:
        """Settle a running download; false when it was no longer running (cancelled).

        ``staging`` is removed before the status is written, so a reader that sees
        the failure also sees the folder gone. A removal that raises is logged and
        the status is still recorded. ``cleanup`` runs before the status of a
        running download is committed, so no reader sees the status first.
        """
        if staging is not None:
            try:
                shutil.rmtree(staging)
            except FileNotFoundError:
                pass
            except OSError as e:
                LOG.warning("could not remove %s: %s", staging, e)
        now = utcnow()
        with self.index.write() as conn:
            cur = conn.execute(
                "UPDATE downloads SET status = ?, error = ?, error_kind = ?, files = ?,"
                " file_digests = ?, result_path = ?, info_json = ?, captions = ?, title = COALESCE(?, title), bytes = COALESCE(?, bytes),"
                " fetch_record = ?,"
                " finished_at = ?, updated_at = ?,"
                " progress = CASE WHEN ? = 'completed' THEN 100 ELSE progress END"
                " WHERE id = ? AND status = 'running'",
                (status, error, error_kind, json.dumps(files or []), json.dumps(digests or {}),
                 (files or [None])[0], info_json, json.dumps(captions or []), title,
                 size, None if fetch_record is None else json.dumps(fetch_record),
                 now, now, status, download_id))
            settled = cur.rowcount > 0
            if settled and cleanup is not None:
                cleanup()
            return settled


def _terminate(proc: subprocess.Popen) -> None:
    """Stop a yt-dlp run and the programs it started (its own session)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return

    def _reap():
        try:
            proc.wait(TERMINATE_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    threading.Thread(target=_reap, name=f"reap-{proc.pid}", daemon=True).start()
