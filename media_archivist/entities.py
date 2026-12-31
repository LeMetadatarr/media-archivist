"""Entity sidecar I/O and merge logic."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import List

from media_archivist._atomic import atomic_write_text
from media_archivist.storage import read_sidecar
from mediavocab.models import ExternalIds
from metadatarr.resolve.entities import (
    EntityKind,
    EntityRecord,
    EntityRole,
    EntitySidecar,
    ProviderEntity,
    _normalize_name,
    allocate_entity_id,
)

LOG = logging.getLogger("media_archivist.entities")

# what a source writes when it has no id, and an empty field
_NO_ID = frozenset({"", "-", "0", "n/a", "na", "nan", "none", "null", "unknown"})

# The kinds that name a work or an artist itself. An edition of a work (an ISBN,
# a release, a recording) or an uploader's channel is not in the list: one work
# can have several of those.
_NAMING_IDS = frozenset("""
    imdb tmdb_movie tmdb_tv tvdb tvmaze trakt_id wikidata anilist_id mal_id anidb_id
    fanedit_id rawg_id igdb_id apple_podcast_id podcast_index_id iheart_podcast_id
    musicbrainz_work musicbrainz_artist musicbrainz_label
    discogs_artist audiodb_artist_id bandcamp_band_id metal_archives_band
    metal_archives_artist metal_archives_label youtube_music_artist_browse_id
    iheart_artist_id tmdb_person imdb_person anilist_staff_id anilist_studio_id
    anilist_character_id mal_person_id mal_studio_id mal_character_id
""".split())


def without_placeholders(ids: ExternalIds) -> ExternalIds:
    """*ids* with no value where the source says that it has none."""
    return ids.model_copy(update={field: None for field, value in ids
                                  if field != "extra" and str(value).strip().casefold() in _NO_ID})


def external_id_conflicts(a: ExternalIds, b: ExternalIds) -> List[str]:
    """The fields where both sides have an id and the two differ in more than
    case and outer spaces."""
    conflicts = []
    for field in type(a).model_fields:
        if field == "extra":
            continue
        va, vb = (str(getattr(side, field)).strip().casefold() for side in (a, b))
        if va != vb and va not in _NO_ID and vb not in _NO_ID:
            conflicts.append(field)
    return conflicts


def other_work_or_artist(a: ExternalIds, b: ExternalIds) -> List[str]:
    """The conflicts that show that *a* and *b* name two works or two artists."""
    return [f for f in external_id_conflicts(a, b) if f in _NAMING_IDS]


def _entities_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".entities.json")


def load_entities(db_path: str) -> EntitySidecar:
    from media_archivist import rekey  # it reads the entities through this module

    rekey.warn_pending(db_path)
    p = _entities_path(db_path)
    if not p.exists():
        return EntitySidecar()
    return read_sidecar(p, EntitySidecar.model_validate)


def save_entities(db_path: str, sidecar: EntitySidecar) -> Path:
    p = _entities_path(db_path)
    atomic_write_text(str(p), sidecar.model_dump_json(indent=2))
    return p


def upsert_entity(sidecar: EntitySidecar, candidate: ProviderEntity) -> str:
    """Insert or update a :class:`ProviderEntity`; return its ``entity_id``.

    Merge strategy (in order):

    1. External-ID match — if we already have a record whose id was derived
       from the same dominant external id, absorb new aliases / external_ids
       into it.
    2. Name-based collapse — if two providers give *different* external ids
       for the same real entity (e.g. AniList's ``anilist_studio_id`` vs
       Jikan's ``mal_studio_id`` for "Sunrise"), the second upsert finds an
       existing record of the same role with a matching normalized name and
       merges into it, accumulating both ids on one record. A record with
       another id of a kind that names the artist stays apart.
    3. New record — genuinely unseen entity; allocate and insert.
    """
    role = candidate.role
    eid = allocate_entity_id(role, name=candidate.name,
                             external_ids=candidate.external_ids)
    rec = sidecar.entities.get(eid)
    if rec is None:
        # Secondary: look for same role + normalized name already under a
        # different id (cross-provider id mismatch for the same real entity).
        norm = _normalize_name(candidate.name)
        existing = next(
            (r for r in sidecar.entities.values()
             if r.role == role and _normalize_name(r.name) == norm
             and not other_work_or_artist(r.external_ids, candidate.external_ids)),
            None,
        )
        rec = existing
    if rec is None:
        rec = EntityRecord(
            id=eid,
            role=role,
            kind=candidate.kind,
            name=candidate.name,
            external_ids=candidate.external_ids,
        )
        sidecar.entities[eid] = rec
    else:
        rec.external_ids = without_placeholders(rec.external_ids).merge(candidate.external_ids)
        rec.touch()
    for alias in (candidate.name, *candidate.aliases):
        rec.merge_alias(alias)
    return rec.id


def attach_work(sidecar: EntitySidecar, entity_id: str, canonical_id: str) -> None:
    rec = sidecar.entities.get(entity_id)
    if rec is None:
        LOG.warning("attach_work: entity %s not found — was upsert_entity called first?",
                    entity_id)
        return
    if canonical_id and canonical_id not in rec.works:
        rec.works.append(canonical_id)
        rec.touch()


def entities_by_role(sidecar: EntitySidecar, role: EntityRole) -> List[EntityRecord]:
    """Group entities by their role-on-works (DIRECTOR, ACTOR, LABEL, …)."""
    return [r for r in sidecar.entities.values() if r.role == role]


def entities_by_kind(sidecar: EntitySidecar, kind: EntityKind) -> List[EntityRecord]:
    """Group entities by their structural mediavocab ``EntityKind``
    (PERSON / GROUP / ORGANISATION / …)."""
    return [r for r in sidecar.entities.values() if r.kind == kind]
