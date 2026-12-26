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
- A movie layout folder with an empty `movie.nfo` counts as the folder of another
  entry. To repair it, put back the file from a copy, or write into it
  `<movie><uniqueid type="media-archivist">ID</uniqueid></movie>` with the id of
  the entry.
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
| `.subscriptions.json` | the commands for subscriptions stop. A server whose index is missing or not complete does not start, and names the file |
| `.collections.json` | the commands for collections stop |
| `.links.json` | a reader stops. `link` computes the file again from the database and writes over it |
| `.tasks.json` | the server takes `.tasks.json.bak`, also when `.tasks.json` is missing. When neither can be read, it starts with no tasks and keeps a copy of each broken file as `.tasks.json.broken` and `.tasks.json.bak.broken`. Until the copies are made, the server does not write over the broken files and holds the task list in memory |

`quarantine-list` reads only its sidecar. `snapshot` refuses a database that
cannot be read. To keep a copy of a broken file for a rescue, use the tools of
your system.

A server whose index (`.index.sqlite3`) is missing or not complete does not start
when the database or `.subscriptions.json` cannot be read: it names the file, so
repair it first. A request that the server refuses for such a file saves nothing.

`sync-subscriptions` exits with status 1 when a subscription fails.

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

Run one server for a database, and stop it before you edit the task list.

To clear the task list, stop the server, then remove `.tasks.json` and
`.tasks.json.bak`. When you remove only `.tasks.json`, the tasks come back from
the backup, and the unfinished ones run again. The server does not read the
`.broken` files.

The package makes no other copy. When you have none, move the database aside to
start an empty one, together with its sidecars.

### Concurrency

Several handles, threads and processes can write one database. `store()` locks
`<db>.lock`, a file next to the database, while it reads the database and writes
it. When the file changed since the handle loaded it, `store()` puts what the
handle changed onto the file:

- A row that one writer added, changed or removed stays so.
- Two writers that change different fields of one row keep both.
- When two writers change one field, the last one wins. A list is one field:
  when two writers each add a tag to the `tags` of one row, one list stays.
- When one removes a row that the other changes, the last one wins. A row that
  is deleted during a `canonicalize` run comes back when the run writes its
  result on it.

A handle does not see the rows of other writers until it loads again. So two
archive runs can read the same item two times, and the database keeps one row
for its URL.

A writer waits 30 seconds for the lock. Then `store()` raises `BusyError`, writes
nothing and says that the database is busy. `canonicalize` and the quarantine
decisions take this lock before they write their results, so none of their
results is written. The conversion of an older database and the journal of a
stopped run stay done. A decision holds the lock only while it writes. At the
end of a run, `canonicalize` waits 10 minutes, and says so in the log after 30
seconds, because to give up there loses the answers of the providers.
A command prints one line and exits with status 1. The server answers 409. The system
frees the lock of a process that ends or dies, and the file `<db>.lock` stays.
It holds nothing.

The lock needs a file system with file locks. It uses `flock` on POSIX and
`msvcrt.locking` on Windows. When the file system has none, or `<db>.lock`
cannot be opened, the log says so and the write goes on without a lock. On a
network drive, run writers on one machine only, or check that the drive supports
locks between machines. A release without this lock ignores it.

A file that cannot be parsed stops the `store()` of a handle that loaded it
before, so that the handle does not write over it.

`canonicalize` and the quarantine decisions also hold a lock for their whole
run, see [One writer at a time](canonical.md#one-writer-at-a-time).

A command or request that changes a subscription, and a sync that stores its
result, holds `<db>.subscriptions.json.lock` from its read to its write, so
changes from different processes all stay. No lock is held while a sync reads
its source. A change waits 30 seconds for the lock, then the server answers 409
and a command exits with status 1. A sync waits up to 10 minutes to store its
result. Then the rows are saved, the state of the subscription is not, and the
sync ends as failed.

A command or request that changes a saved collection holds
`<db>.collections.json.lock` from its read to its write, so changes at the same
time all stay. It waits 30 seconds for the lock, then the server answers 409 and
a command exits with status 1.

---
[← Schema & Validation](schema.md) · [Home](index.md) · [Canonical View & Dedupe →](canonical.md)
