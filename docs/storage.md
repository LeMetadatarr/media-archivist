# Storage format

media-archivist keeps two files per database. The JSON database
(`talks.json`) is the archive: the raw rows as each source gave them, plain
JSON that diffs well and is what gets exported and published. The working
index (`talks.index.sqlite3`, beside it) is what a running server uses to
answer queries and to remember its own state: which subscription lists which
video and since when, durations and upload dates for filtering, back-off
pauses after YouTube's bot check, settings, download and export records.

The working index is SQLite in WAL mode, so readers never wait for the
writer, and every write takes the write lock before it reads, so two
threads or two processes changing the same record never lose either change.
Its schema is described in the docstring of `media_archivist/indexdb.py` and
grows by numbered migration steps in `media_archivist/index_migrations/`,
each applied once and recorded in the index's `migrations` table.
The index must sit on a local filesystem: WAL mode shares memory between
the processes using the file, which NFS and CIFS mounts do not provide, so
keep the database on local disk or point the server at a copy that is.

The first time a server opens a database, the index is created and filled
from what the JSON database already knows: each row's duration, upload date,
channel and metadata timestamps, and the subscriptions sidecar. The JSON
files are only read. That import runs once; later starts find it recorded
and skip it.

Nothing in the working index is the only copy of a video's metadata. If the
file is lost or damaged, stop the server, move the `.index.sqlite3` file
(and its `-wal` and `-shm` companions) aside and start again: the index is
rebuilt from the JSON database, and a re-index of the subscriptions
restores the memberships and first-seen times the JSON does not hold.
Pauses, settings and download history start empty in that case.

## The JSON database

The JSON database is a plain JSON file validated by the
`media_archivist.models.MediaArchive` envelope.

### Envelope format

```json
{
  "_meta": {
    "schema_version": 2,
    "archivist_version": "0.1.0",
    "created": "2026-04-29T15:32:34+00:00",
    "last_synced": "2026-04-29T15:33:01+00:00",
    "source_mix": { "youtube": 137, "bandcamp": 42 }
  },
  "entries": {
    "https://www.youtube.com/watch?v=abc": { "source": "youtube", "url": "...", "videoId": "abc", "title": "..." },
    "https://x.bandcamp.com/track/y":      { "source": "bandcamp", "url": "...", "title": "..." }
  }
}
```

`_meta.source_mix` is recomputed on every store. Useful for `stats` and
dataset metadata.

### Storage classes

```python
from media_archivist.storage import (
    EnvelopeJsonStorage,        # explicit path
    EnvelopeJsonStorageXDG,     # auto-placed under ~/.local/share/media_archivist/
)
```

Both subclass the corresponding `json_database.JsonStorage*` and behave
like a `dict[str, dict]` in memory (URL → entry). The envelope is only
materialised on load and on `store()`.

`JsonArchivist.__init__` selects between them based on the `db_path` /
`db_name` constructor argument:

```python
from media_archivist import YoutubeArchivist

YoutubeArchivist(db_path="./talks.json")              # EnvelopeJsonStorage
YoutubeArchivist(db_name="talks")                     # EnvelopeJsonStorageXDG
```

### Diff-friendliness

The on-disk format is sorted-key indented JSON. Source-faithful raw rows
mean a `git diff` shows exactly what changed in the upstream metadata, no schema gymnastics.

### Crash safety

The package writes a whole file in one way. This applies to the envelope, the
sidecars, the dedupe and export files, and the `.strm`, `.m3u` and `.nfo` files.
The content goes into a temporary file in the same folder, is flushed to disk,
and then replaces the destination. A crash leaves the old file or the new one,
never a part of either. Content that cannot be serialised leaves the old file as
it was.

- A file keeps its mode, its access list and its extended attributes. A new
  file follows the umask, but a new `.subscriptions.json` has mode 0600, because
  a feed address can hold a secret.
- A file that has mode 0600 keeps it. To let another user or service read it,
  run `chmod 0644` on it one time.
- A symbolic link stays, and the file that it names gets the content. This also
  applies to `.strm`, `.m3u` and movie layout files. Only the export into a
  library root replaces no link and follows none.
- A read-only file is replaced, and the new file is read-only too.
- The `.strm` and `.nfo` files of `export-strm`, the `movie.nfo` of the movie
  layout and the backup of the task list are not flushed to disk. After a power
  loss one can be empty. Run `export-strm` again for its files. The export into
  a library root flushes its files.
- A pipe or a device takes the content itself.
- The folder must be writable, also when the file is. A second hard link to the
  file keeps the old content, and the new file belongs to the user that wrote it.

Canonicalization writes several files per run — the entity, canonical, and
quarantine sidecars plus the envelope. It commits them in a fixed order:
sidecars first, envelope last.

1. `.entities.json`
2. `.aliases.json`, with the old targets
3. `.canonical.json`
4. `.aliases.json`, with the new targets
5. `.quarantine.json`
6. the envelope (`_meta.canonical_id` / `_meta.canonical_status` stamps)

The sidecars are derivable annotations keyed by entry id; the envelope stamps
are the commit point. A crash before the envelope is stored leaves
stamped-but-richer sidecars that the next run simply overwrites. Because the
stamps land last, a crash can never leave envelope stamps pointing at sidecar
records that were never persisted.

### A file that cannot be read

A file of a database can be cut short, emptied, saved in another encoding, or
replaced by something else. The package then stops with an error that names the
file and the copies next to it. It writes nothing over that file.

| File | What happens when it cannot be read |
|---|---|
| the database | what reads it stops: a scan, `canonicalize`, a quarantine decision, an import, the server |
| `.canonical.json`, `.quarantine.json`, `.entities.json`, `.aliases.json`, `.titles.json` | `canonicalize` and the quarantine decisions stop. A conversion makes no copies |
| `.rekey.json`, the journal of a stopped run | `canonicalize` and the quarantine decisions stop |
| `.subscriptions.json` | the commands for subscriptions stop. A server that has no `.index.db` yet does not start |
| `.collections.json` | the commands for collections stop |
| `.links.json` | a reader stops. `link` computes the file again from the database and writes over it |
| `.tasks.json` | the server takes `.tasks.json.bak`, also when `.tasks.json` is missing. When neither can be read, it starts with no tasks and keeps a copy of the broken file as `.tasks.json.broken`. To start an empty list, remove `.tasks.json` and `.tasks.json.bak` |

`quarantine-list` reads only its sidecar. `snapshot` copies the database as it
is, broken or not, and `sync-subscriptions` exits with status 0. A server that
has no `.index.db` yet does not start when the database cannot be read: repair
the database first.

A command prints one line and exits with status 1. The server answers 409 with
that line. The `canonicalize` button of the web page gets 400 with it.

An empty database file is a new database when no other file of a database with
rows is next to it. When a `.canonical.json`, `.quarantine.json`,
`.entities.json`, `.aliases.json` or `.bak` file is there, the empty file is an
error.

The error names the `.bak` files next to the file that can be read. To get
out, put back a copy of the file:

- your own backup
- a snapshot in `.snapshots/`, which the `snapshot` command makes, for the
  database only
- the `*.before-permanent-ids.bak` or `*.before-title-version-N.bak` set, which
  a conversion makes. Put back the whole set, not one file
- for the task list, `.tasks.json.bak`

The package makes no other copy. When you have none, move the database aside to
start an empty one, together with its sidecars.

### Concurrency

`json_database` provides per-file locking (`ComboLock`) on the
`<filename>.lock` sentinel under `$TMPDIR`. The envelope wrapper inherits
this lock. Concurrent `media-archivist` invocations against the same DB
file serialise on the lock.

`canonicalize` and the quarantine decisions also hold a lock for their whole
run, see [One writer at a time](canonical.md#one-writer-at-a-time).

---
[← Schema & Validation](schema.md) · [Home](index.md) · [Canonical View & Dedupe →](canonical.md)
