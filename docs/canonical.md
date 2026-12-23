# Canonical view, fingerprint & dedupe

`media_archivist` keeps **per-source raw rows** on disk (diff-stable,
source-faithful) and computes a **canonical `MediaEntry` view** on read.
This enables source-agnostic queries, cross-source dedup, and dataset
exports without rewriting stored data.

## Two-tier model

```
Disk (raw)                              In-memory (canonical view)
───────────────                         ─────────────────────────
Raw{Youtube,YoutubeMusic,...}Entry  ──▶  MediaEntry
                                         id, source, url, title, tags,
                                         artist?, album?, duration?,
                                         published?, thumbnail?,
                                         is_live, explicit, stream?,
                                         raw: {...source-specific...}
```

Adapters live at `media_archivist/views.py`. The dispatcher
`to_media_entry(raw)` picks the right one by `raw["source"]`.

## The `Index` SDK

```python
from media_archivist import Index

idx = Index("./talks.json")
print(len(idx), "entries")

for e in idx.view(where='artist=="Foo" and duration>180',
                  source="bandcamp", has_stream=True, limit=20):
    print(e.url, e.duration, e.stream)
```

`Index.view(...)` filters by:

| Filter         | Type                  | Notes |
| -------------- | --------------------- | ----- |
| `where`        | `str` (sandboxed expr) | See *--where* below. |
| `source`       | source string         | One of `youtube`, `youtube_music`, `bandcamp`, `soundcloud`, `internet_archive`. |
| `has_stream`   | `bool`                | Restrict to entries with / without a resolved stream URL. |
| `explicit`     | `bool`                | (YT-Music) Restrict to explicit-flagged tracks. |
| `grep`         | `str`                 | Substring match on the title. |
| `limit`        | `int`                 | Yield at most N entries. |

## `--where` expression language

Sandboxed Python-like syntax evaluated against the canonical entry.
Identifiers refer to entry fields. Ordering comparisons against `None`
fail closed (no `TypeError`).

| Allowed                                                                 | Denied |
| ----------------------------------------------------------------------- | --- |
| `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`                        | attribute access (`title.upper()`) |
| `and`, `or`, `not`                                                       | function calls except `len`, `lower`, `upper` |
| `+ - * / % //`                                                           | imports, list/dict comprehensions, lambdas |
| `len(...)`, `lower(...)`, `upper(...)`                                  | name lookups outside the entry's fields |

Examples:

```bash
media-archivist list  --db-file talks.json --canonical \
    --where 'duration>180 and source=="bandcamp"'

media-archivist urls  --db-file talks.json --canonical --has-stream

media-archivist export --db-file talks.json --canonical --format jsonl \
    --where 'len(tags)>0 and not explicit' -o filtered.jsonl
```

## Fingerprint & link

`media_archivist.canon` computes cross-source fingerprints from
`(normalized_artist, normalized_title)` (parens / `feat.` / punctuation
are stripped). Within a fingerprint group, candidates are clustered by
duration tolerance (default ±2 s) so live versions, remixes and edits
don't collapse together.

```bash
media-archivist link --db-file talks.json
# → writes talks.links.json next to the source file
```

The sidecar is a plain JSON map:

```json
{
  "<sha1>":   ["<id-bandcamp>", "<id-youtube_music>"],
  "<sha1>:1": ["<id-bandcamp-live>", "<id-soundcloud-live>"]
}
```

The source DB is **not modified**, `link` only writes the sidecar.

## Dedupe

```bash
media-archivist dedupe --db-file talks.json \
    --output canonical.jsonl \
    --prefer bandcamp,internet_archive,youtube_music,soundcloud,youtube
```

The output is a JSONL of `MediaEntry` rows. Within each fingerprint
group, the entry from the highest-ranked source wins. The discarded
entries are attached as `raw.alternates`. Singletons pass through
untouched.

## Default source preference

Controlled by `media_archivist.canon.DEFAULT_PREFERENCE`:

```python
("bandcamp", "internet_archive", "youtube_music", "soundcloud", "youtube")
```

The default favours sources that ship a direct stream URL (Bandcamp,
IA), then audio-quality-focused metadata (YT-Music), with general
YouTube as a last resort. Override with `--prefer` for any reason
(e.g. when training a model where you actually want the YouTube
audio track).

## When fingerprinting fails

- Rows missing either `artist` or `title` are skipped (no reliable key).
- Wildly different durations stay separate via the cluster step.
- Cover versions, remasters, etc. share a fingerprint *and* a duration, they will collapse. If that is undesirable for your dataset, run
  `dedupe` per-source (`--source youtube_music` etc.) instead of
  globally.

## Sidecar consistency

`canonicalize` writes the entity, canonical, and quarantine sidecars and the
envelope through atomic replaces, in a fixed sidecars-first / envelope-last
order (see [Crash safety](storage.md#crash-safety)). The envelope is stored
exactly once per run, after all three sidecars are on disk, so the
`_meta.canonical_id` stamps — the commit point — can never reference sidecar
records that failed to persist. A crash mid-run leaves at worst richer sidecars
than the envelope stamps, which the next run overwrites.

## Decisions of a person

`quarantine-resolve` puts the row in a record and marks that a person chose it.
The web page and the JSON API do the same. Later `canonicalize` runs leave the
row there, and do not ask a provider for it.

`quarantine-reject` puts the row in a record of its own and takes it out of
every other record. A row that a person linked is different: it stays in the
linked record, and gets no new one. If the rejected proposal is the linked
record, the reject is the later decision, and the row leaves it.

A link that an older release made has no mark, so a reject takes the row out of
it. The command, the web page and the log name each record that the row leaves.
To put the row back, link it to that record:

```bash
media-archivist quarantine-resolve --db-file talks.json \
    --row-id <row> --canonical-id <record>
```

A record that loses its last row stays in the file, because a stamp or an entity
file can name it. The record counts do not include it.

`<db>.titles.json` lists the rows that stay under `held`, and the linked rows
also under `linked`. To let a run place a row again, remove the row from the two
lists and from the `members` of the record.

## Title versions

A canonical ID is a hash of the signals of a work, and the hash depends on how
`mediavocab` normalises a title. `<db>.titles.json` holds the title version of
the stored IDs. No file means version 1.

When the installed `mediavocab` has another version, the next `canonicalize`
computes the IDs again from the stored signals, before it asks a provider:

- A record moves to its new ID. The rows and the entity file follow.
- Two records with one new ID become one record.
- No row leaves its record. A rejected record keeps its ID, and a quarantined
  row stays in quarantine.

Version 1 cut a title at "ft" or "feat" inside a word, so it took "Left Behind"
and "Left 4 Dead" for one title. A record can hold both. No file says whether a
person or a run put a row in a record, so such a row stays, and later runs do
not add it to another record. The counts name these rows as "rows kept with
another title", and `<db>.titles.json` lists them under `held`. To let a run
place a row again, remove its line from that list and its ID from the `members`
of the record.

The new hash also holds the content form of a work, such as a trailer, and it
takes "eng" and "English" for "en". A stored trailer moves to its own ID. Two
records that differ only in the spelling of the language become one.

To see the counts and change nothing:

```bash
media-archivist canonicalize --db-file talks.json --dry-run
# title version 1 -> 2: records before 3, after 3, changed 2
```

Upgrade `media_archivist` before `mediavocab`, or both at the same time. A
`canonicalize` of an older `media_archivist` with the new `mediavocab` adds a
second record for each work with a new ID, and the move cannot take all rows out
of their second record. `--no-stamp` adds no stamp, but the move still writes
the new ID into a row that already has a stamp.

On a local Linux or macOS disk, a second `canonicalize` waits while the first
one computes the IDs. On Windows or on a network disk, do not run two at the
same time: the second one can write over the `.bak` files.

Before you install an older version of the two packages, put the `.bak` files
back under their names, and remove `talks.titles.json`. The older versions put
rows in two records if they read the new files, and a later upgrade does not
repair that.

Before the first change, each file gets a copy, such as
`talks.canonical.json.before-title-v2.bak`. Keep free disk space of at least
two times the size of the database and its `.canonical`, `.quarantine` and
`.entities` files, for the copies, the journal and the writes. The new content goes to
`talks.rekey.json` first. If a run stops, the next `canonicalize`,
`quarantine-resolve` or `quarantine-reject` finishes it, and a command that only
reads prints a warning. Remove the copies when you do not need them.

---
[← Storage Format](storage.md) · [Home](index.md) · [Disambiguation & External IDs →](disambiguation.md)
