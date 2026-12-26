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

`canonicalize` writes the entity, alias, canonical and quarantine sidecars and the
envelope through atomic replaces, in a fixed sidecars-first / envelope-last
order (see [Crash safety](storage.md#crash-safety)). The envelope is stored
exactly once per run, after all four sidecars are on disk, so the
`_meta.canonical_id` stamps — the commit point — can never reference sidecar
records that failed to persist. A crash mid-run leaves at worst richer sidecars
than the envelope stamps, which the next run overwrites.

## Decisions of a person

`quarantine-resolve` puts the row in a record and marks that a person chose it.
The web page and the JSON API do the same. A `--canonical-id` that names no record
is refused, unless it is the proposal of the row: the row stays in quarantine.
The command exits with status 1 and the API answers 404. Later `canonicalize`
runs leave the row there, and do not ask a provider for it. A stopped decision
can leave the row in quarantine although its record holds it: send the decision
again. A stopped move can leave the row in its old record: it stays there until
you send the decision again. It can also leave the ID from before in the stamp of
the row. Once the row is out of quarantine,
`canonicalize` writes the ID of its record there. A record that loses its last row
by this, to a record of the same title and artist, is retired: its ID leads to
the chosen record. No record that holds a row by a person takes that way.

`quarantine-reject` puts the row in a record of its own and takes it out of
every other record. A row that a person linked is different: it stays in the
linked record, and gets no new one. If the rejected proposal is the linked
record, the reject is the later decision, and the row leaves it.

A record that holds a rejected row never joins another record on its own, also
when a person linked further rows to it. Two records that look the same after a
reject are joined with `quarantine-resolve --row-id <row> --canonical-id
<other id>`, for each row of one of them.

A link that an older release made has no mark, so a reject takes the row out of
it. The command, the web page and the log name each record that the row leaves.
To put the row back, link it to that record:

```bash
media-archivist quarantine-resolve --db-file talks.json \
    --row-id <row> --canonical-id <record>
```

`<db>.titles.json` lists the rows that stay under `held`, and the linked rows
also under `linked`. A row that followed a
[decision about an external ID](#other-ids-another-work) is a linked row.

A person can end a hold in two ways. Move the row with `quarantine-resolve`, which
holds it in the new record. Or, to let a run place the row again, remove it from
`held` and `linked` by hand, and from the `members` of the record.

A hold keeps a row in a record. When no record holds a held row, and
`canonicalize` puts it into a record other than the held one without a decision,
it removes the hold. The later runs then treat the row as any other row. The log
names each row and the record that it was held for. When you restore the files of a
database from copies, put back all files of a set together: a run between two of
them can remove a hold, and the decision of a person with it.

## One writer at a time

`canonicalize`, `quarantine-resolve` and `quarantine-reject` run one at a time
on a database, also from the server and from several processes. Databases in one
folder share this lock.

`canonicalize` holds the lock for its whole run, the requests to the providers
included. During a long run, the server therefore refuses decisions.
An archive run does not wait for this lock, and the rows that it adds during the
run stay, see [Concurrency](storage.md#concurrency).

A decision from the command line waits until the lock is free. A second
`canonicalize` waits too. A request of the server waits 30 seconds, for a
decision and for a run. Then the JSON API answers 409, and the web page says why
it did nothing. Try again later. A bulk action waits up to 30 seconds for each
row. The server works on 8 such requests at a time, so that the other pages stay
open. Many decisions at once on a large database can thus get the 409 without a
run.

`canonicalize --dry-run` only reads, and it does not wait.

On Windows and on a network disk, the lock holds between the threads of one
process only. There, do not run a command while the server or another command
writes the records of the database.

## Record IDs

A canonical ID looks like a hash and is not one. A record takes the hash of its
signals when it is created, and keeps that ID. The signals that the record
learns later, and a new title version, do not change it.

`<db>.aliases.json` maps each other string that leads to a record: a fingerprint
(the hash of a set of signals), a retired ID or a
[decision about an external ID](#other-ids-another-work).

```json
{"version": 1, "title_version": 2, "aliases": {"<fingerprint or retired id>": "<record id>"}}
```

`canonicalize` finds the record of a row in this order:

1. A record that holds the row and has the same fingerprint. Where two records
   share a fingerprint, each row thus stays in its own.
2. The record that the aliases, or a record ID, name for the fingerprint, when
   no signal of the row disagrees with that record.
3. A record that holds the row and has the same title, and the same artist
   where both have one, when no other signal of the row disagrees with it. The record learns the new signals, and
   the new fingerprint leads to it. A title or an artist that is only alike, such
   as another episode number, is not the same.
4. No record: a new one. When its fingerprint is a retired ID, the new record
   takes that ID again.

### Other IDs, another work

A record found by rules 2 to 4 can have an external ID of the same kind as the
new answer, with another value. When the kind names a work or an artist itself
(`imdb`, `tmdb_movie`, `musicbrainz_artist`, `wikidata` and others, see
`_NAMING_IDS` in `media_archivist/entities.py`), a row that the record does not
hold does not join it. The row goes to
[quarantine](disambiguation.md#quarantine-policy), with the record as the
candidate and both IDs in the conflict, and the record does not change. An ID of
an edition, such as an ISBN, a release or a MusicBrainz release group, can
differ for one work and does not stop the join. Case and outer spaces do not
make two IDs, and a placeholder such as `n/a` or `0` is no ID.

The row waits until you decide, or until a later run answers the question. A
provider that is silent, that gives no ID of that kind, or that disagrees
answers nothing, and no other quarantine takes the place of the question. An ID
equal to the one of the record joins the row. A new title, artist or medium on
the row ends the question.

- `quarantine-resolve` puts the row in that record. Use it when the two IDs name
  one thing, for example an ID that its source merged into another. The record
  keeps its own ID.
- `quarantine-reject` puts the row in a record of its own.

`<db>.aliases.json` remembers the decision: the record that asked, the kind, the
ID, and the record that took the row. A later row with that ID goes to the same
record with no question. A release that does not read these entries keeps them
and asks again.

A wrong decision holds for later rows too. To undo it, move each row that it
placed with `quarantine-resolve --row-id <row> --canonical-id <id>`. A move takes
back every decision that led to the record that the row leaves, so the next row
with such an ID asks again. Rows that the record holds stay in it.

Each reject gives the row a record of its own. A later row with the same ID goes
to the record of the last decision. A row that follows a decision stays in that
record, as a row that you placed by hand. It stays also when its provider later corrects the ID or goes silent. To
move it, use `quarantine-resolve`.

The chosen record can hold another ID of a further kind. A row that differs there
waits, with the chosen record as the candidate.

A row that you give the title and artist of another record waits when the two
have different IDs. It does not move to that record on its own.

The entities do not take the decision: an artist that you accepted by a second
ID still has two records in [the entities](entities.md).

A row that a record holds stays in it. No run splits a record. An older release
could join two works, and it did not store the second ID. To find such a record,
look in [the entities](entities.md) for a record with two artists of one name: a
later `canonicalize` adds the second one, when a provider gives its ID.
`quarantine-resolve --row-id <row> --canonical-id <id>` moves a row to the record
that you choose.

When a record learns a signal and then has the fingerprint of another record,
the two join, unless their external IDs disagree. The older record stays, and
the ID of the other one leads to it. Records that have one fingerprint after a
new title version both stay.

A row that goes to another record leaves its old one, also when you accept it
from quarantine. When the old record loses its last row, and has the same title,
and the same artist where both have one:

- The same medium, and no signal or external ID disagrees: the old record is
  retired. Its ID and its aliases lead to the new record, which gets its
  external IDs, relations and variants.
- Another medium, such as a video that becomes music or a new label of `enrich
  --content-type`: its ID and its aliases lead to the new record. The new record
  gets nothing else, because providers for another medium gave those facts. A
  record that a person put a row into stays.

Any other record with no rows stays in the file, because a stamp or an entity
file can name it: the row left for another title or artist, for a year or a
runtime that disagrees (except by an accept), or by a reject. The record counts
do not include it.

A row stamp, the web entry page, `entities-show`, `quarantine-resolve
--canonical-id` and the `canonical_id` of the accept request take a retired ID.
`canonicalize` and the accept write the new ID into each row stamp that holds a
retired one.

A run that stops while it writes these files loses no retired ID, and each
alias leads where a complete run sends it. It writes `<db>.aliases.json` before
and after the canonical file. The first write keeps the old targets, and holds
the new ones under `then`. The new ones count when the canonical file is the one
that the run wrote. An older release does not read `then`.

A missing `<db>.aliases.json` is built again from the records, and the log says
so. The new file does not know the IDs that were retired, and it holds no
decision about an external ID. A file that cannot be
read stops `canonicalize` and the quarantine decisions with an error that names
it. Repair it, or move it away. The entry views then log the error and follow no
alias.

A command that stops for such a file, or for copies that cannot be made, prints
one line and exits with status 1. The server answers with that line: status 507
for the copies, and 400 or 409 for the alias file. The web page shows the line
for the copies.

## Title versions

A fingerprint depends on how `mediavocab` normalises a title.
`<db>.titles.json` holds the title version of a database. No file means version
1.

When the installed `mediavocab` has another version, or there is no alias file,
the next `canonicalize` first converts the database. It writes
`<db>.aliases.json`, then `title_version` in `<db>.titles.json`, and changes no
other file. No record, stamp or entity file moves, and no two records become
one. A run that stops converts again.

Where two records have one fingerprint, both stay, and the fingerprint leads to
the one that was created first (then the smaller ID). The log counts these
fingerprints.

Version 1 cut a title at "ft" or "feat" inside a word, so it took "Left Behind"
and "Left 4 Dead" for one title. A record can hold both. Such a row stays in its
record, and `canonicalize` does not ask a provider for it.

The same holds under a higher title version that tells apart texts that an older
one took for one. Title version 3 keeps "Ft." before the name of a place and
drops a platform tag such as "[PS2]". It also reads an edition and a source
format in more detail. "Live in Ft. Worth" and "Live in Ft. Lauderdale" stay in
one record, with its ID. So do two rows for which a provider gives the editions
"Final Cut (2007)" and "Final Cut". Two records that become equal both stay, and
a new row goes to one of them. To split such a record, move one row to the record of its own work
with `quarantine-resolve --row-id <row> --canonical-id <record>`. A new row of
that work makes this record. No command makes a new record for a row that is
there.

### Copies before a higher title version

A higher title version can come with other changes of the stored values. For
example, `mediavocab` can stop accepting a country that is not an ISO 3166 code,
and the next write then removes that text from the records. So the first write
under a higher title version copies `<db>.json` and, where they are there, the
`.canonical.json`, `.quarantine.json`, `.entities.json`, `.aliases.json` and
`.titles.json` files next to it. The end of a copy is
`.before-title-version-<n>.bak`, with the new version as `<n>`. A database
without `<db>.aliases.json` gets the
[`.before-permanent-ids.bak` copies](#older-releases). A run that stops can add
the `.before-title-version-<n>.bak` set too. That set is from after the stop. To
go back to the release that made the database, use the
`.before-permanent-ids.bak` set. If you worked with the older release after the
stop, use the `.before-title-version-<n>.bak` set: it holds that work. Then
install the older release too, as in [Older releases](#older-releases).

`canonicalize` and each quarantine decision make these copies before they
change anything, from the command line, the web page and the API. The copy of
`<db>.json` is made last. A set with that copy is whole, and it is never
replaced. A set without it is not whole: do not put it back. The next write
copies every file again. Without room for the copies, or when one fails,
`canonicalize` and the decisions stop with an error and do not change the
database. The copies stay until you delete them, and they take about as much
space as the database and its files.

To go back:

1. Stop every program that uses the database.
2. Make sure that `<db>.json.before-title-version-<n>.bak` is there.
3. Delete each of the `.canonical.json`, `.quarantine.json`, `.entities.json`,
   `.aliases.json` and `.titles.json` files that has no
   `.before-title-version-<n>.bak` copy next to it.
4. Rename each `.before-title-version-<n>.bak` file to the name of its file, in
   place of that file.
5. Move any other set of copies away. A set that stays can stop new copies of
   its kind.
6. Install the `mediavocab` version that you used before, before you start
   anything.

Work that was done after the copies is not in them.

To see the counts and change nothing:

```bash
media-archivist canonicalize --db-file talks.json --dry-run
# title version 1 -> 2: records 3, aliases 3, fingerprints that two or more records share 0; the first write copies 4 files, 13793 bytes, to *.before-permanent-ids.bak
```

The last part of the line names the copies that the first write makes, when it
makes any.

### Older releases

**There is no way back without the copies.** Before the first write that needs
the conversion, it copies `<db>.json` and, where they are there, the
`.canonical.json`, `.quarantine.json`, `.entities.json` and `.titles.json` files
next to it. A copy has the name of its file and the end
`.before-permanent-ids.bak`. The copy of `<db>.json` is made last. A set with
that copy is whole, and it is never replaced. A set without it is not whole, and
the next write copies every file again. Without room for the copies, or when one
fails, the conversion stops with an error and does not change the database. `.before-title-v<n>.bak` files of an older release
are not used and not changed.

The copies hold the database as it was before the first write of this release.
Work that was done later is not in them. To go back:

1. Stop the server, and every other `media-archivist` command on the database.
2. Make sure that `<db>.json.before-permanent-ids.bak` is there.
3. Delete `<db>.aliases.json`. Delete each of the `.canonical.json`,
   `.quarantine.json`, `.entities.json` and `.titles.json` files that has no
   `.before-permanent-ids.bak` copy next to it.
4. Rename each `.before-permanent-ids.bak` file to the name of its file, in place
   of that file.
5. Move any other set of copies away. A set that stays can stop new copies of
   its kind.
6. Install the older release and the `mediavocab` version that you used with it,
   before you start anything.

A database that this release created was not converted and has no copies.

A decision that was made with release 0.31.9a1 as the last action there is asked
for again: the first `canonicalize` puts the row back in quarantine.

An older release does not read `<db>.aliases.json`, so it does not find a record
whose ID is no longer the hash of its signals. Release 0.31.14a1 on a converted
database did this:

- With `mediavocab` 2.0.1a3 (title version 1), a work whose record had learned a
  year got a second record. The stamp of its row moved there, and the row stayed
  in the first record too.
- With a `mediavocab` of title version 2, the same happened to each record whose
  ID was a version 1 hash that differs in version 2. Here two rows that version 1
  had joined went to two new records, and their stamps moved.

Upgrade `media_archivist` before `mediavocab`, or both at the same time.

---
[← Storage Format](storage.md) · [Home](index.md) · [Disambiguation & External IDs →](disambiguation.md)
