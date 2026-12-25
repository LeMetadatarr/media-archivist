# Entities & relations

Most things you index are not just *works*, a track has an artist
(maybe several), a film has a director and a cast, a podcast has a
host, a book has an author, an album collects tracks.
`media_archivist` models these as separately tracked **entities** with their
own stable ids, separate from the per-work `canonical_id`.

## Identity layers

```
local row id   sha1(source:url), per source row
canonical_id   per *work*, fixed once set
entity_id      sha1(kind:dominant_external), per *artist / actor / album / ...*
```

A `canonical_id` looks like a hash and is not one
([Record IDs](canonical.md#record-ids)). The `works` of an entity can hold a
retired ID, and `entities-show` follows it.

Every layer is independently allocated. An entity exists whether or
not the works it appears in have been canonicalized yet.

## Two enums: EntityKind and EntityRole

Two separate enums serve different purposes.

`mediavocab.EntityKind`, **structural**: what shape the entity record is.

| Kind           | Meaning                                              |
| -------------- | ---------------------------------------------------- |
| `PERSON`       | A human being (actor, director, author, narrator, …).|
| `GROUP`        | An ensemble: band, orchestra, film crew, etc.        |
| `ORGANISATION` | Label, studio, publisher, distributor, channel.      |
| `SERIES`       | A franchise or connected series of works.            |
| `DEVICE`       | Software agent or hardware (rare).                   |
| `OTHER`        | Anything structurally unclassifiable.                |

`metadatarr.resolve.entities.EntityRole`, **relational**: what role the
entity plays in a specific work. Carries only contribution roles. Release
variants live on `ProviderMatch.variants`, not as a relation role
(`metadatarr/resolve/entities.py:39`).

| Role          | Typical use                                          |
| ------------- | ---------------------------------------------------- |
| `artist`      | Music performer or recording project.                |
| `label`       | Record label or publishing imprint.                  |
| `channel`     | A YouTube / Bandcamp / SoundCloud profile.           |
| `studio`      | Production studio (film, anime).                     |
| `actor`       | On-screen cast member.                               |
| `voice_actor` | Voice cast.                                          |
| `director`    | Director or showrunner.                              |
| `producer`    | Producer credit.                                     |
| `composer`    | Music composer (film score, song co-write).          |
| `writer`      | Screenwriter or lyricist.                            |
| `narrator`    | Audiobook / documentary narrator.                    |
| `host`        | Podcast / interview host.                            |
| `author`      | Book author.                                         |
| `other`       | Anything else.                                       |

`ProviderEntity.role` (required) drives which `EntityRole` bucket the entity
lands in. `ProviderEntity.kind` is optional, if omitted it is auto-derived
from `role.to_mediavocab_kind()` (`metadatarr/resolve/entities.py:83`).

`EntityRecord` stores both: `role` (the relational label) and `kind` (the
structural shape). Query helpers accept either axis:

```python
from media_archivist.entities import entities_by_role, entities_by_kind
from metadatarr.resolve.entities import EntityRole
from mediavocab import EntityKind

# All directors (by relational role)
directors = entities_by_role(sidecar, EntityRole.DIRECTOR)

# All person-shaped entities (by structural kind)
people = entities_by_kind(sidecar, EntityKind.PERSON)
```

`entities_by_role`, `media_archivist/entities.py:98`
`entities_by_kind`, `media_archivist/entities.py:103`

## Relations on a `CanonicalRecord`

Each `CanonicalRecord.relations` is a `dict[role, list[entity_id]]`.

```json
{
  "canonical_id": "…",
  "signals": { "title": "Tenet", "year": 2020, "country": "US", "medium": "movie" },
  "external_ids": { "imdb": "tt6723592", "tmdb_movie": 577922 },
  "relations": {
    "director": ["e_xxx"],
    "actor":    ["e_yyy", "e_zzz", "e_aaa"]
  },
  "members": ["row_id_1", "row_id_2"]
}
```

## Sidecar layout

```
<db>.json                 raw rows
<db>.canonical.json       work records (gain `relations`)
<db>.aliases.json         fingerprints and retired work IDs
<db>.quarantine.json      pending review
<db>.entities.json        entities
<db>.links.json           fingerprint clusters
<db>.tasks.json           server scheduler state
```

`<db>.entities.json` shape:

```json
{
  "version": 1,
  "entities": {
    "<entity_id>": {
      "id": "<entity_id>",
      "role": "artist",
      "kind": "GROUP",
      "name": "Aphex Twin",
      "aliases": ["AFX"],
      "external_ids": {
        "musicbrainz_artist": "f22942a1-…",
        "wikidata":           "Q23874"
      },
      "members": [],
      "works":   ["<canonical_id>", "<canonical_id>"],
      "first_seen": "…",
      "last_updated": "…"
    }
  }
}
```

`role` is the `EntityRole` value. `kind` is the `EntityKind` (structural
shape) auto-derived unless explicitly provided by the provider.

`aliases` holds the other names that `upsert_entity` got for the record, the
aliases of each `ProviderEntity` included. It does not repeat `name`, and an
alias never joins two records.

`upsert_entity` joins two entities of one role and one name, also when two
providers know them by IDs of different kinds. It does not join them when they
have two values of one kind that names the artist or the work, such as two
`musicbrainz_artist` IDs: they are two records with one name. A candidate that
has the same dominant ID as a record joins that record.

## Allocation rule

`allocate_entity_id(role, *, name, external_ids)`, `metadatarr/resolve/entities.py:214`

1. If the candidate has any *dominant external id* for its role, the
   `entity_id` is `sha1("<role>|ext:<dominant>")`. Two providers
   reporting the same MBID always converge.
2. Else, `entity_id = sha1("<role>|name:<normalized>")`. Same name
   collapses to one entity. The resulting record's `external_ids`
   accumulate as more providers chime in.

The "dominant external id" is per-role, defined in
`_dominant_external_id(ext, role)`, `metadatarr/resolve/entities.py:145`.
For `artist` that's MusicBrainz first, then metal-archives band id, then
Wikidata. For `actor` / `director` / `producer` it's TMDB person id first,
then IMDb, then AniList staff id. For `release` it's `musicbrainz_release`
first, then `fanedit_id`. For `author` it's OLID first, then Goodreads.
The point is to pick the most stable identifier each ecosystem owns.

## Provider contract

`ProviderMatch.relations` is `dict[Role, list[ProviderEntity]]`.
Providers populate roles they actually return:

| Provider         | Roles populated                                  |
| ---------------- | ------------------------------------------------ |
| `musicbrainz`    | `artist`, `album`                                |
| `tmdb` (movie)   | `actor` (top 20), `director`, `producer`, `writer`, `composer` |
| `tmdb` (tv)      | `actor` (top 20), `director` (creators), `producer`, `writer`, `composer` |
| `wikidata`       | (currently work-level only. Cross-refs go into `external_ids`) |

Third-party providers extend the same shape, see
[`docs/disambiguation.md`](./disambiguation.md) for the
`MetadataProvider` contract.

## Querying

The canonical view exposes both the resolved names (`relations`) and
raw ids (`relation_ids`):

```python
from media_archivist import Index

idx = Index("./music.json")
for e in idx.view(where='"Aphex Twin" in relations.artist'):
    print(e.url, e.relations)
```

`--where` supports dotted access against any dict-valued field on the
view: `relations.artist`, `relations.director`, `external_ids.imdb`,
`external_ids.musicbrainz_artist`. Method calls on strings (e.g.
`title.upper()`) remain forbidden.

## CLI

```bash
# After running canonicalize (which populates the entity sidecar)…

# Dump every artist:
media-archivist entities-list --db-file talks.json --kind artist

# Show one entity plus the works it appears in:
media-archivist entities-show --db-file talks.json \
    --entity-id 0f01848834a94cfd27e8b259ef32fa8856215854

# Counts per kind + total works each kind appears in:
media-archivist entities-stats --db-file talks.json
```

## Common queries

```bash
# Every work whose director is X:
media-archivist list --db-file films.json --canonical \
    --where '"Christopher Nolan" in relations.director'

# Every track on a labelled album:
media-archivist list --db-file songs.json --canonical \
    --where 'len(relations.album) > 0'

# Cross-source dedup that ignores the work-level fingerprint and
# instead asks: "what artists do we have, and how many tracks each?"
media-archivist entities-stats --db-file songs.json
```

## Verification

`test/test_entities.py` covers the full surface (11 tests, fully
offline via stub providers): allocation rule, sidecar round-trip,
`upsert_entity` alias merging, idempotent `attach_work`,
canonicalize populates entities, two providers sharing an MBID
converge, `Index.view()` resolves names, `--where` dotted access
works on relations and rejects string-method calls.

---
[← Disambiguation & External IDs](disambiguation.md) · [Home](index.md) · [Release Variants →](variants.md)
