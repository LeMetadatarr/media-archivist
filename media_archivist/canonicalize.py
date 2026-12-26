"""Canonicalize orchestrator — runs providers, applies quarantine policy,
maintains the canonical/quarantine sidecars and stamps ``_meta.canonical_*``
on each row.

The source DB is otherwise untouched (raw fields are not perturbed). Only
``_meta.canonical_id`` and ``_meta.canonical_status`` are written into the
row, so diffs stay minimal.
"""
from __future__ import annotations

import functools
import hashlib
import logging
import secrets
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from mediavocab import MediaType, PlaybackType, infer_playback_type
from media_archivist._atomic import atomic_write_text
from media_archivist.entities import (
    attach_work,
    external_id_conflicts,
    load_entities,
    other_work_or_artist,
    without_placeholders,
    save_entities,
    upsert_entity,
)
from media_archivist.index import Index
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.enriched import CONTENT_TYPE_CLASSIFIER
from media_archivist.models.raw import Source
from media_archivist.models.canonical_record import (
    CanonicalRecord,
    CanonicalSidecar,
    ProviderHit,
    QuarantineEntry,
    QuarantineSidecar,
)
from metadatarr.resolve.entities import EntitySidecar
from mediavocab.models import ExternalIds
from mediavocab.models.signals import SignalConflict, Signals, compare_signals as compare, merge_signals as merged, signal_hash
from media_archivist.providers import active_providers, all_providers
from metadatarr.resolve.base import MetadataProvider, ProviderMatch
from media_archivist.storage import EnvelopeJsonStorage, read_sidecar, writing

LOG = logging.getLogger("media_archivist.canonicalize")


# ---------------------------------------------------------------------------
# Sidecar I/O
# ---------------------------------------------------------------------------

def render_conflict(conflict) -> str:
    """Render a quarantine ``conflict`` as a human-readable one-liner.

    ``QuarantineEntry.conflicts`` holds :class:`SignalConflict` objects (produced
    by canonicalization), but the HTTP/UI layers surface conflicts as plain
    strings. Accepts either a ``SignalConflict`` or an already-formatted string
    so callers never have to care which they hold.
    """
    if isinstance(conflict, str):
        return conflict
    signal = getattr(conflict, "signal", None)
    ours = getattr(conflict, "ours", None)
    theirs = getattr(conflict, "theirs", None)
    if signal is None:
        return str(conflict)
    return f"{signal}: {ours!r} ≠ {theirs!r}"


def _canonical_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".canonical.json")


def _quarantine_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".quarantine.json")


def load_canonical(db_path: str) -> CanonicalSidecar:
    from media_archivist import rekey

    rekey.warn_pending(db_path)
    p = _canonical_path(db_path)
    if not p.exists():
        return CanonicalSidecar()
    return read_sidecar(p, CanonicalSidecar.model_validate)


def save_canonical(db_path: str, sidecar: CanonicalSidecar) -> Path:
    p = _canonical_path(db_path)
    atomic_write_text(str(p), sidecar.model_dump_json(indent=2))
    return p


def load_quarantine(db_path: str) -> QuarantineSidecar:
    from media_archivist import rekey

    rekey.warn_pending(db_path)
    p = _quarantine_path(db_path)
    if not p.exists():
        return QuarantineSidecar()
    return read_sidecar(p, QuarantineSidecar.model_validate)


def save_quarantine(db_path: str, sidecar: QuarantineSidecar) -> Path:
    p = _quarantine_path(db_path)
    atomic_write_text(str(p), sidecar.model_dump_json(indent=2))
    return p


# ---------------------------------------------------------------------------
# Signal extraction
# ---------------------------------------------------------------------------

_SOURCE_TO_MEDIUM: Dict[str, MediaType] = {
    "youtube": MediaType.GENERIC,        # YT is mixed; default OTHER unless tags hint
    "youtube_music": MediaType.MUSIC,
    "bandcamp": MediaType.MUSIC,
    "soundcloud": MediaType.MUSIC,
    "internet_archive": MediaType.GENERIC,
}

_MEDIA_TYPES = {media_type.value: media_type for media_type in MediaType}

# Maps content_type classifier values (stored in _meta.enriched.content_type)
# or explicit medium tags to (MediaType, content_genres) tuples. Cultural
# genres (anime, manga) live in content_genres per spec axiom 2; the
# MediaType reflects the canonical schema (EPISODIC_SERIES for anime,
# COMIC for manga).
_CONTENT_TYPE_TO_MEDIUM: Dict[str, Tuple[MediaType, List[str]]] = {
    "movie": (MediaType.MOVIE, []),
    "film": (MediaType.MOVIE, []),
    "tv": (MediaType.EPISODIC_SERIES, []),
    "tv_show": (MediaType.EPISODIC_SERIES, []),
    "series": (MediaType.EPISODIC_SERIES, []),
    "music": (MediaType.MUSIC, []),
    "music_video": (MediaType.MUSIC_VIDEO, []),
    "book": (MediaType.BOOK, []),
    "audiobook": (MediaType.AUDIOBOOK, []),
    "audio_book": (MediaType.AUDIOBOOK, []),
    "podcast": (MediaType.PODCAST, []),
    "audiodrama": (MediaType.AUDIO_DRAMA, []),
    "audio_drama": (MediaType.AUDIO_DRAMA, []),
    "anime": (MediaType.EPISODIC_SERIES, ["anime"]),
    "manga": (MediaType.COMIC, ["manga"]),
    "game": (MediaType.GAME, []),
    "video_game": (MediaType.GAME, []),
}


def signals_from_entry(entry: MediaEntry) -> Signals:
    """Extract a Signals bag from a canonical row.

    The result is a *query* Signals (spec §5.10 role 1): used to gate
    provider dispatch and seed cross-source consolidation. Modality is
    derived from the resolved medium via
    :func:`mediavocab.infer_playback_type` so the resolver's routing gate
    can route by `(media, playback_type, content_genres)`. Rows whose medium
    is GENERIC / PLAYLIST / NOT_MEDIA leave playback_type unset — they are
    intentionally underspecified and the consumer's verb (or a later
    enrichment pass) is expected to fill it in.
    """
    medium = _SOURCE_TO_MEDIUM.get(entry.source.value, MediaType.GENERIC)
    content_genres: List[str] = []

    # Honour an explicit medium tag written by a prior enrichment pass or by
    # the user into _meta.medium / _meta.enriched.content_type.label.
    raw = entry.raw or {}
    meta = raw.get("_meta") or {}
    block = (meta.get("enriched") or {}).get("content_type") or {}
    explicit_medium = meta.get("medium") or block.get("label")
    if explicit_medium:
        key = str(explicit_medium).lower().strip()
        mapped = _CONTENT_TYPE_TO_MEDIUM.get(key)
        # The classifier writes MediaType values: its "tv" is a channel, while
        # "tv" from a user is a series.
        if not meta.get("medium") and block.get("classifier") == CONTENT_TYPE_CLASSIFIER:
            mapped = (_MEDIA_TYPES[key], []) if key in _MEDIA_TYPES else mapped
            # The source of a youtube_music row is better evidence than its title.
            if entry.source == Source.YOUTUBE_MUSIC:
                mapped = None
        if mapped:
            medium, extra_genres = mapped
            content_genres = list(extra_genres)

    # Upgrade YouTube/IA rows to MUSIC when they carry music-specific metadata.
    # This lets music providers match them without waiting for a content_type
    # enrichment pass first.
    if medium == MediaType.GENERIC and (entry.album or (entry.artist and entry.duration)):
        medium = MediaType.MUSIC

    # Derive a playback_type routing hint from the resolved medium. UNKNOWN
    # (GENERIC / PLAYLIST / NOT_MEDIA) stays None — gating on it would
    # exclude every provider, and the mediavocab gate treats None as
    # "no preference."
    playback_type = None
    if medium is not None:
        inferred = infer_playback_type(medium)
        if inferred is not PlaybackType.UNKNOWN:
            playback_type = inferred

    raw_year = None
    if entry.published:
        try:
            raw_year = int(str(entry.published)[:4])
        except (TypeError, ValueError):
            raw_year = None
    return Signals(
        title=entry.title or None,
        artist=entry.artist or None,
        runtime=entry.duration,
        year=raw_year,
        medium=medium,
        playback_type=playback_type,
        content_genres=content_genres,
    )


# ---------------------------------------------------------------------------
# Provider orchestration
# ---------------------------------------------------------------------------

def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_lookup(provider: "MetadataProvider", signals: Signals) -> Optional["ProviderMatch"]:
    try:
        return provider.lookup(signals)
    except Exception:
        LOG.exception("provider %s raised unexpectedly", provider.name)
        return None


def _safe_list_variants(provider: "MetadataProvider",
                        external_ids: ExternalIds,
                        signals: Signals) -> list:
    try:
        return provider.list_variants(external_ids, signals) or []
    except Exception:
        LOG.exception("provider %s list_variants raised unexpectedly", provider.name)
        return []


def _select_providers(names: Optional[Sequence[str]]) -> List[MetadataProvider]:
    if not names:
        return active_providers()
    registry = all_providers()
    out: List[MetadataProvider] = []
    for n in names:
        if n not in registry:
            raise ValueError(f"unknown provider: {n}")
        p = registry[n]
        if not p.is_available():
            LOG.warning("provider %s is not available (missing key/url); skipping", n)
            continue
        out.append(p)
    return out


def _providers_for(providers: List[MetadataProvider], medium: Optional[MediaType],
                   content_genres: Optional[List[str]] = None,
                   ) -> List[MetadataProvider]:
    """Return the subset of *providers* that match *(medium, content_genres)*.

    Providers with an empty ``media`` set are treated as universal w.r.t.
    media type. ``genre_filter`` adds an optional secondary gate so
    anime/manga-only providers can be selected without a fake
    ``MediaType.ANIME`` value (see ``MetadataProvider`` docstring).

    When *medium* is ``None`` or ``GENERIC``, the routing is fully
    permissive — every provider is returned so nothing is silently skipped
    during early signal extraction.
    """
    if (not medium) or medium == MediaType.GENERIC:
        return list(providers)
    tags = set(content_genres or [])
    out = []
    for p in providers:
        if p.media and medium not in p.media:
            continue
        if p.genre_filter and not (tags & p.genre_filter):
            continue
        out.append(p)
    return out


def _consolidate(matches: List[ProviderMatch], local: Signals
                 ) -> Tuple[Optional[Signals], ExternalIds, List[ProviderHit]]:
    """Merge provider matches; return (consolidated_signals, external_ids, log).

    Returns ``(None, …)`` if providers disagree on signals OR on a shared
    external ID — the caller will quarantine in both cases.
    """
    consolidated = local
    external = ExternalIds()
    log: List[ProviderHit] = []
    for m in matches:
        if compare(consolidated, m.signals):
            return None, external, log
        id_conflicts = external_id_conflicts(external, m.external_ids)
        if id_conflicts:
            LOG.warning(
                "provider %s conflicts on external id(s) %s — quarantining",
                m.provider, id_conflicts,
            )
            return None, external, log
        consolidated = merged(consolidated, m.signals)
        external = external.merge(without_placeholders(m.external_ids))
        log.append(ProviderHit(provider=m.provider, matched_at=_utcnow(),
                               confidence=m.confidence))
    return consolidated, external, log


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

RUN_WAIT_S = 600.0  # for the database lock, at the end of a canonicalize run


def _one_writer(run):
    """Run *run* while no other writer of the records runs (see
    :func:`~media_archivist.rekey.one_at_a_time`)."""
    @functools.wraps(run)
    def locked(db_path: str, *args, wait: Optional[float] = None, **kwargs):
        from media_archivist import rekey

        with rekey.one_at_a_time(db_path, wait):
            return run(db_path, *args, **kwargs)
    return locked


@_one_writer
def canonicalize(db_path: str, *,
                 providers: Optional[Sequence[str]] = None,
                 stamp_rows: bool = True,
                 max_workers: int = 8,
                 ) -> Tuple[CanonicalSidecar, QuarantineSidecar, EntitySidecar]:
    """Run providers across every row and update the sidecars.

    Returns the (canonical, quarantine, entities) sidecar triple after
    persisting them and the aliases. Stamps ``_meta.canonical_id`` /
    ``_meta.canonical_status`` on each row when ``stamp_rows=True``.

    The envelope is stored exactly once, at the very end of the run, after all
    sidecars are on disk. Row stamps accumulate in memory during the loop
    and are committed by that single :meth:`store`. This enforces the
    sidecars-first / envelope-last consistency contract: the sidecars are
    derivable annotations keyed by entry id, while the envelope's
    ``_meta.canonical_id`` stamps are the commit point that must land last so
    they never reference sidecar records that failed to persist.
    """
    from media_archivist import rekey  # it reads the sidecars through this module

    chosen = _select_providers(providers)
    if not chosen:
        LOG.warning("no providers active — canonicalization is a no-op")
    rekey.rekey(db_path)
    canonical = load_canonical(db_path)
    prints = rekey.fingerprints(db_path, canonical.records)
    aliases = rekey.load_aliases(db_path, canonical.records, prints)
    before = dict(aliases)
    quarantine = load_quarantine(db_path)
    entities = load_entities(db_path)

    db = EnvelopeJsonStorage(db_path)
    idx = Index(db_path)
    rows: List[MediaEntry] = list(idx.view())
    held = rekey.held_rows(db_path)

    links = _Links({}, {}, {fp: set(ids) for fp, ids in prints.items()})
    for fp, ids in prints.items():
        for cid in ids:
            links.hashes[cid] = canonical.records[cid].signals, fp
    for cid, held_by in canonical.records.items():
        for member in held_by.members:
            links.homes.setdefault(member, set()).add(cid)
    for key, cid in aliases.items():
        links.leads.setdefault(cid, set()).add(key)
    stored = set(links.homes)  # rows that a record of the file holds
    links.rejected = rekey.rejected_rows(db_path)
    links.placed = {rekey.resolve(cid, canonical.records, aliases) for cid in held.values()}

    for entry in rows:
        kept = rekey.resolve(held.get(entry.id), canonical.records, aliases)
        record = canonical.records.get(kept)
        if record is None or entry.id not in record.members:
            record = next((canonical.records[cid] for cid in sorted(links.homes.get(entry.id, ()))
                           if cid in canonical.records and (
                               entry.id in held  # a stopped decision: it stays
                               or rekey.joined_by_older_version(canonical.records[cid], entry))), None)
        if record is not None:
            # it stays where it is (see rekey); its stamp can be lost by an import
            meta = (db.get(entry.url) or {}).get("_meta") or {}
            stamped = rekey.resolve(meta.get("canonical_id"), canonical.records, aliases)
            # a row that a person placed keeps its record: a stopped decision
            # leaves the id from before in its stamp
            wrong = stamped is None or held.get(entry.id) and stamped != record.canonical_id
            if stamp_rows and entry.id not in quarantine.entries and wrong:
                _stamp(db, entry.url, status="matched", canonical_id=record.canonical_id)
            continue
        try:
            _canonicalize_one(
                entry, chosen, canonical, quarantine, entities,
                db, aliases, links, max_workers=max_workers, stamp_rows=stamp_rows,
            )
        except Exception:
            # One malformed/edge-case record must not abort the whole batch —
            # every other row's progress (already accumulated in-memory and
            # persisted below) would otherwise be silently lost.
            LOG.exception("canonicalize: row %s raised unexpectedly; skipping", entry.id)
            _stamp(db, entry.url, status="unmatched")

    # Write-ordering contract: sidecars first, envelope last.
    #   1. .entities.json  2. .aliases.json  3. .canonical.json
    #   4. .aliases.json  5. .quarantine.json  6. envelope
    # The first write of the aliases keeps the targets that the records on disk
    # have, and adds where each goes next. So a stop on either side of the
    # canonical file loses no retired id: load_aliases follows the entries.
    # The sidecars are derivable annotations keyed by entry id; the envelope's
    # _meta.canonical_id stamps are the commit point. A crash before the
    # envelope store leaves stamped-but-richer sidecars, which the next run
    # simply overwrites. Because the stamps land last, a crash can never leave
    # envelope stamps pointing at sidecar records that were never persisted.
    if stamp_rows:
        _restamp(db, canonical.records, aliases)  # a row handled before a join
    # a busy database stops this before a file is written. The wait is long: to
    # give up here loses what the providers answered
    # a hold keeps a row in a record. A row that this run puts into another one
    # without a decision has none: its record is gone, or never got the row
    freed = {row for row, cid in held.items()
             if row not in stored and row not in links.followed and links.homes.get(row)
             and rekey.resolve(cid, canonical.records, aliases) not in links.homes[row]}
    with writing(db_path, RUN_WAIT_S):
        save_entities(db_path, entities)
        rekey.save_aliases(db_path, {**aliases, **before}, canonical, aliases)
        # A decision placed these rows: no later run works them out again. Held
        # before the records are written, so that none has such a row without its
        # hold; a hold for a row that its record does not have is ignored.
        # a row that leaves a record is held once the records say so: a held row
        # that they do not show in its new record stays in the old one
        if freed:
            # the only place where a person can find these decisions again
            LOG.warning("canonicalize drops the hold of %d row(s), which it put into another "
                        "record. To put a row back, use quarantine-resolve --row-id <row> "
                        "--canonical-id <record>.%s", len(freed),
                        "".join(f"\n  row {row} was held for {held[row]}"
                                for row in sorted(freed)))
            rekey.release(db_path, freed)
        entering = {row: cid for row, cid in links.followed.items() if row not in stored}
        if entering:
            rekey.hold(db_path, entering, linked=True)
        save_canonical(db_path, canonical)
        if len(entering) < len(links.followed):
            rekey.hold(db_path, links.followed, linked=True)
        rekey.save_aliases(db_path, aliases)
        save_quarantine(db_path, quarantine)
        if stamp_rows:
            db.store()
        rekey.mark(db_path)
    return canonical, quarantine, entities


def _canonicalize_one(entry: MediaEntry,
                      chosen: List[MetadataProvider],
                      canonical: CanonicalSidecar,
                      quarantine: QuarantineSidecar,
                      entities: EntitySidecar,
                      db: EnvelopeJsonStorage,
                      aliases: Dict[str, str],
                      links: "_Links",
                      *, max_workers: int, stamp_rows: bool) -> None:
    """Canonicalize a single row in-place against the shared sidecars."""
    local = signals_from_entry(entry)
    # Skip rows we can't match: no title, or music rows with no artist signal.
    if not local.title:
        _stamp(db, entry.url, status="unmatched")
        return
    if local.medium == MediaType.MUSIC and not local.artist:
        _stamp(db, entry.url, status="unmatched")
        return

    matches: List[ProviderMatch] = []
    eligible = _providers_for(chosen, local.medium, local.content_genres)
    n_workers = max(1, min(len(eligible), max_workers))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(_safe_lookup, p, local): p for p in eligible}
        for fut in as_completed(futures):
            m = fut.result()
            if m is not None:
                matches.append(m)

    # A row that waits because of an id keeps that question while its title,
    # artist and medium stay: no other quarantine takes its place.
    waiting = quarantine.entries.get(entry.id)
    asked = {c.signal for c in waiting.conflicts
             if c.signal.startswith("external_ids[")} if waiting else set()
    if asked and not (_same_name(waiting.proposed_signals, local)
                      and waiting.proposed_signals.medium == local.medium):
        asked = set()

    # Verify each match against our local signals; collect conflicts.
    verified: List[ProviderMatch] = []
    first_conflict = None
    for m in matches:
        conflicts = compare(local, m.signals)
        if conflicts:
            first_conflict = (m, conflicts)
            continue
        verified.append(m)

    if first_conflict is not None and not verified:
        if asked:
            _stamp(db, entry.url, status="quarantined")
            return
        # Provider returned but disagreed — quarantine.
        m, conflicts = first_conflict
        cand_signals = merged(local, m.signals)
        cid = signal_hash(cand_signals)
        quarantine.entries[entry.id] = QuarantineEntry(
            row_id=entry.id,
            candidate_canonical_id=cid,
            conflicts=conflicts,
            proposed_signals=cand_signals,
        )
        _stamp(db, entry.url, status="quarantined")
        return

    consolidated, external, log = _consolidate(verified, local)
    # no answer that gives the kind of the id answers the question
    unanswered = asked and (consolidated is None or asked.isdisjoint(
        f"external_ids[{kind}]" for kind, value in external if value is not None))
    if unanswered:
        _stamp(db, entry.url, status="quarantined")
        return
    if consolidated is None:
        # Two providers disagreed with each other — quarantine.
        quarantine.entries[entry.id] = QuarantineEntry(
            row_id=entry.id,
            conflicts=[],
            proposed_signals=local,
        )
        _stamp(db, entry.url, status="quarantined")
        return

    key = signal_hash(consolidated)
    canonical_id = _record_for(entry.id, key, consolidated, canonical, aliases, links) or key
    rec = canonical.records.get(canonical_id)
    # a row that the record holds stays in it: no run splits a record
    differ = (rec and entry.id not in rec.members
              and other_work_or_artist(rec.external_ids, external))
    covered = set()
    while differ:
        # a person said before which record takes a row with these ids
        decided = {_decided(canonical_id, f"external_ids[{kind}]", getattr(external, kind),
                            canonical.records, aliases) for kind in differ}
        if len(decided) != 1 or None in decided:
            break
        [canonical_id], covered = decided, covered | set(differ)
        rec = canonical.records[canonical_id]
        # that record can hold another id of a further kind, with its own question
        differ = [kind for kind in other_work_or_artist(rec.external_ids, external)
                  if kind not in covered]
    if differ:
        LOG.warning("record %s has other external id(s) %s — quarantining", canonical_id, differ)
        quarantine.entries[entry.id] = QuarantineEntry(
            row_id=entry.id,
            candidate_canonical_id=canonical_id,
            conflicts=[SignalConflict(signal=f"external_ids[{kind}]",
                                      ours=getattr(rec.external_ids, kind),
                                      theirs=getattr(external, kind))
                       for kind in differ],
            proposed_signals=local,
        )
        _stamp(db, entry.url, status="quarantined")
        return
    before = links.fingerprint(rec) if rec else None
    rec = rec or CanonicalRecord(canonical_id=canonical_id, signals=consolidated)
    learned = merged(rec.signals, consolidated)
    if learned != rec.signals:
        rec.signals = learned
    rec.external_ids = without_placeholders(rec.external_ids).merge(external)
    if entry.id not in rec.members:
        rec.members.append(entry.id)
    for hit in log:
        rec.log_hit(hit)
    # Merge provider-supplied relations into the entity sidecar.
    for match in verified:
        for role, candidates in (match.relations or {}).items():
            for cand in candidates:
                # Force the candidate's role to match the relations-dict key
                # so the role-key on ProviderEntity always agrees with where
                # it ended up in the relations map.
                if cand.role != role:
                    cand = cand.model_copy(update={"role": role})
                eid = upsert_entity(entities, cand)
                rec.add_relation(role, eid)
                attach_work(entities, eid, canonical_id)
        # Variants emitted directly on the match.
        for variant in (match.variants or []):
            eid = upsert_entity(entities, variant)
            if eid not in rec.variants:
                rec.variants.append(eid)
            attach_work(entities, eid, canonical_id)

    # Fan out to variant-aware providers when requested.
    # Check both the raw local signals and the consolidated result (a
    # provider match may have set include_variants=True via merged()).
    if local.include_variants or consolidated.include_variants:
        variant_eligible = _providers_for(chosen, local.medium, local.content_genres)
        n_workers = max(1, min(len(variant_eligible), max_workers))
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            vfuts = {
                pool.submit(_safe_list_variants, p, rec.external_ids, local): p
                for p in variant_eligible
            }
            for vfut in as_completed(vfuts):
                for variant in vfut.result():
                    eid = upsert_entity(entities, variant)
                    if eid not in rec.variants:
                        rec.variants.append(eid)
                    attach_work(entities, eid, canonical_id)

    rec.touch()
    canonical.records[canonical_id] = rec
    aliases.pop(canonical_id, None)  # a retired id whose signals are a record again
    # what led here, and what the record knows now, both find it again
    for alias in (key, links.fingerprint(rec)):
        if alias not in canonical.records:
            if aliases.get(alias) not in canonical.records:
                aliases[alias] = canonical_id
                links.leads.setdefault(canonical_id, set()).add(alias)
    _move(entry.id, canonical_id, canonical, aliases, links)
    if links.fingerprint(canonical.records[canonical_id]) != before:
        canonical_id = _join(canonical_id, canonical, aliases, links)

    if covered:
        links.followed[entry.id] = canonical_id
        links.placed.add(canonical_id)

    # Clear any prior quarantine for this row — we matched.
    quarantine.entries.pop(entry.id, None)

    if stamp_rows:
        _stamp(db, entry.url, status="matched", canonical_id=canonical_id)


@dataclass
class _Links:
    """Indexes of one run over the records."""
    homes: Dict[str, Set[str]]   # row id -> the ids of the records that hold it
    leads: Dict[str, Set[str]]   # record id -> the aliases that lead to it
    prints: Dict[str, Set[str]]  # fingerprint -> the ids of records that can have it
    hashes: Dict[str, Tuple[Signals, str]] = field(default_factory=dict)
    rejected: Set[str] = field(default_factory=set)  # rows that a reject placed
    placed: Set[str] = field(default_factory=set)    # records a person put a row into
    followed: Dict[str, str] = field(default_factory=dict)  # row id -> record of a decision

    def fingerprint(self, record: CanonicalRecord) -> str:
        """``signal_hash`` of the record's signals, computed once while they stay."""
        known = self.hashes.get(record.canonical_id)
        if known is None or known[0] is not record.signals:
            known = self.hashes[record.canonical_id] = record.signals, signal_hash(record.signals)
        return known[1]


def _same_name(a: Signals, b: Signals) -> bool:
    """The same title, and the same artist where both have one, as a fingerprint
    normalises them. ``compare`` also takes titles that are only alike."""
    both = a.artist and b.artist
    return (signal_hash(Signals(title=a.title, artist=both and a.artist))
            == signal_hash(Signals(title=b.title, artist=both and b.artist)))


def _record_for(row_id: str, key: str, signals: Signals, canonical: CanonicalSidecar,
                aliases: Dict[str, str], links: _Links) -> Optional[str]:
    """The id of the record for a row with the fingerprint *key*, or ``None``."""
    from media_archivist import rekey

    held_by = sorted((canonical.records[cid] for cid in links.homes.get(row_id, ())
                      if cid in canonical.records), key=rekey._age)
    # where two records share the fingerprint, a row stays in its own
    for record in held_by:
        if key == record.canonical_id or key == links.fingerprint(record):
            return record.canonical_id
    found = rekey.resolve(key, canonical.records, aliases)
    if found and not compare(canonical.records[found].signals, signals):
        return found
    # its record learns what the row, or a provider, knows now
    return next((r.canonical_id for r in held_by
                 if _same_name(r.signals, signals) and not compare(r.signals, signals)
                 or rekey.same_but_for_older_version(r.signals, signals)), None)


def _decision(record_id: str, signal: str, value) -> str:
    """The alias of a decision: what a row does that *record_id* asked about."""
    return f"{record_id} {signal}={str(value).strip().casefold()}"


def _decided(record_id: str, signal: str, value, records: Dict[str, CanonicalRecord],
             aliases: Dict[str, str]) -> Optional[str]:
    """The record that a person chose for rows that *record_id* asks about."""
    from media_archivist import rekey

    wanted = _decision(record_id, signal, value)[len(record_id):]
    return next((rekey.resolve(target, records, aliases) for key, target in aliases.items()
                 if key.endswith(wanted)
                 and rekey.resolve(key[:-len(wanted)], records, aliases) == record_id), None)


def _decisions(entry: Optional[QuarantineEntry], target: str) -> Dict[str, str]:
    """The aliases to add when a person puts the row of *entry* into *target*."""
    if entry is None or entry.candidate_canonical_id is None:
        return {}
    return {_decision(entry.candidate_canonical_id, c.signal, c.theirs): target
            for c in entry.conflicts if c.signal.startswith("external_ids[")}


def _retire(cid: str, target: str, canonical: CanonicalSidecar,
            aliases: Dict[str, str], links: _Links, *, join: bool = True) -> None:
    """Retire the record *cid*: its id and aliases lead to *target*, which takes
    over its facts and external ids when they *join*."""
    from media_archivist import rekey

    records = canonical.records
    old = records.pop(cid)
    if join:
        records[target] = rekey._merge(target, [records[target], old])
    for row_id in old.members:
        links.homes[row_id] = (links.homes.get(row_id, set()) - {cid}) | {target}
    leads = links.leads.setdefault(target, set())
    for key in links.leads.pop(cid, set()) | {cid}:
        if key == cid or aliases.get(key) == cid:
            aliases[key] = target
            leads.add(key)


def _move(row_id: str, target: str, canonical: CanonicalSidecar,
          aliases: Dict[str, str], links: _Links) -> None:
    """Take *row_id* out of every record but *target*. A record that loses its last
    row to the same work is retired: its id becomes an alias."""
    records = canonical.records
    for cid in links.homes.get(row_id, set()) - {target}:
        old = records.get(cid)
        if old is None:
            continue
        old.members.remove(row_id)
        new = records[target]
        if old.members or not _same_name(old.signals, new.signals):
            continue
        if old.signals.medium != new.signals.medium:
            # providers of another medium gave the old facts: only the id goes on
            if cid not in links.placed and links.rejected.isdisjoint(new.members):
                _retire(cid, target, canonical, aliases, links, join=False)
        elif not (compare(old.signals, new.signals)
                  or external_id_conflicts(old.external_ids, new.external_ids)):
            _retire(cid, target, canonical, aliases, links)
    links.homes[row_id] = {target}


def _join(cid: str, canonical: CanonicalSidecar, aliases: Dict[str, str],
          links: _Links) -> str:
    """One record for the fingerprint of *cid*: the oldest one that has it stays.
    Returns its id."""
    from media_archivist import rekey

    records = canonical.records
    key = links.fingerprint(records[cid])
    for other in sorted(links.prints.get(key, set()) - {cid}):
        if (other not in records or links.fingerprint(records[other]) != key
                or external_id_conflicts(records[cid].external_ids, records[other].external_ids)):
            continue
        cid, newer = sorted((cid, other), key=lambda c: rekey._age(records[c]))
        _retire(newer, cid, canonical, aliases, links)
    links.prints.setdefault(links.fingerprint(records[cid]), set()).add(cid)
    if key not in records and aliases.get(key) != cid:
        aliases[key] = cid
        links.leads.setdefault(cid, set()).add(key)
    return cid


def _restamp(db: EnvelopeJsonStorage, records: Dict[str, CanonicalRecord],
             aliases: Dict[str, str]) -> None:
    """Write the record id into each row whose stamp is a retired id."""
    from media_archivist import rekey

    for url, row in list(db.items()):
        old = (row.get("_meta") or {}).get("canonical_id")
        new = rekey.resolve(old, records, aliases)
        if new and new != old:
            db[url] = {**row, "_meta": {**row["_meta"], "canonical_id": new}}


def _stamp(db: EnvelopeJsonStorage, url: str, *,
           status: str, canonical_id: Optional[str] = None) -> None:
    row = db.get(url)
    if row is None:
        return
    meta = dict(row.get("_meta") or {})
    meta["canonical_status"] = status
    if canonical_id is not None:
        meta["canonical_id"] = canonical_id
    elif status != "matched":
        meta.pop("canonical_id", None)
    row["_meta"] = meta
    db[url] = row


# ---------------------------------------------------------------------------
# Quarantine resolution
# ---------------------------------------------------------------------------

class UnknownRecordError(ValueError):
    """A decision names a record that is not there."""


@_one_writer
def quarantine_resolve(db_path: str, row_id: str,
                       canonical_id: Optional[str] = None) -> bool:
    """Accept a quarantined row, as the decision of a person.

    With ``canonical_id`` provided, link to that existing record. With it
    omitted, allocate a new canonical_id from the proposed signals. Later runs
    leave the row in the record.

    A row that is not in quarantine can go to an existing record too, and it
    then leaves its other records: this undoes a reject.

    Raises :class:`UnknownRecordError` for a row in quarantine when
    ``canonical_id`` names no record and is not the proposal of the row.
    """
    from media_archivist import rekey

    rekey.finish_pending(db_path)
    rekey.rekey(db_path)  # so the alias file is there before this decision writes
    canonical = load_canonical(db_path)
    quarantine = load_quarantine(db_path)
    aliases = rekey.load_aliases(db_path, canonical.records)
    before = dict(aliases)
    if canonical_id:
        canonical_id = rekey.resolve(canonical_id, canonical.records, aliases) or canonical_id
    db = EnvelopeJsonStorage(db_path)
    url = _build_row_id_index(db).get(row_id)
    qe = quarantine.entries.pop(row_id, None)
    if qe is None:
        if url is None or canonical_id not in canonical.records:
            return False
    elif canonical_id and canonical_id not in canonical.records \
            and canonical_id != qe.candidate_canonical_id:
        raise UnknownRecordError(f"no record has the id {canonical_id}: "
                                 f"{row_id} stays in quarantine")
    target_id = canonical_id or qe.candidate_canonical_id
    if not target_id and qe.proposed_signals:
        target_id = signal_hash(qe.proposed_signals)
    if not target_id:
        return False
    target_id = rekey.resolve(target_id, canonical.records, aliases) or target_id
    left = [other for other in canonical.records.values() if row_id in other.members]
    for other in left:
        other.members.remove(row_id)
    undone = []
    if qe is None:  # a move by hand: forget what led to the records that the row left
        gone = {other.canonical_id for other in left} - {target_id}
        undone = [key for key, value in aliases.items() if " external_ids[" in key
                  and rekey.resolve(value, canonical.records, aliases) in gone]
        for key in undone:
            del aliases[key]  # ``before`` keeps it until the records are written

    rec = canonical.records.get(target_id) or CanonicalRecord(
        canonical_id=target_id,
        signals=qe.proposed_signals or Signals(),
    )
    if row_id not in rec.members:
        rec.members.append(row_id)
    rec.touch()
    canonical.records[target_id] = rec
    # a record that lost its last row to the same work is retired, its id alone
    rejected = rekey.rejected_rows(db_path) - {row_id}
    placed = {rekey.resolve(cid, canonical.records, aliases)
              for row, cid in rekey.held_rows(db_path).items() if row != row_id}
    retired = [old.canonical_id for old in left
               if old.canonical_id != target_id and not old.members
               and old.canonical_id not in placed and rejected.isdisjoint(rec.members)
               and _same_name(old.signals, rec.signals)]
    with writing(db_path):
        decisions = _decisions(qe, target_id)
        if retired or undone:
            for cid in retired:
                del canonical.records[cid]
                aliases.update({key: target_id for key, value in aliases.items() if value == cid})
                aliases[cid] = target_id
            rekey.save_aliases(db_path, {**aliases, **before}, canonical,  # see canonicalize()
                               {**aliases, **decisions})
        rekey.note_opaque(db_path, target_id, rec.signals)
        aliases.update(decisions)

        # Sidecars first, envelope last (see canonicalize() contract). Held
        # first: a stop leaves no row that is out of quarantine and not held
        rekey.hold(db_path, {row_id: target_id}, linked=True)
        save_canonical(db_path, canonical)
        if retired or decisions or undone:
            rekey.save_aliases(db_path, aliases)
        save_quarantine(db_path, quarantine)
        if url is not None:
            _stamp(db, url, status="matched", canonical_id=target_id)
            _restamp(db, canonical.records, aliases)
            db.store()
        else:
            LOG.warning("quarantine_resolve: row_id %s not found in db", row_id)
    return True


def quarantine_reject(db_path: str, row_id: str, *, wait: Optional[float] = None) -> bool:
    """Reject the quarantine proposal (see :func:`reject_proposal`)."""
    return reject_proposal(db_path, row_id, wait=wait) is not None


@_one_writer
def reject_proposal(db_path: str, row_id: str) -> Optional[Tuple[str, List[str]]]:
    """Reject the quarantine proposal of *row_id*.

    Returns the id of the record that holds the row afterwards and the ids of
    the records that it left, or ``None`` when the row is not in quarantine.

    The row goes to a new record, whose id is derived from the row's signals
    plus a random salt so it can never collide with the rejected proposal, and
    later runs leave it there. A row that a person linked stays in that record,
    unless that record is the rejected proposal.
    """
    from media_archivist import rekey

    rekey.finish_pending(db_path)
    rekey.rekey(db_path)  # so the alias file is there before this decision writes
    canonical = load_canonical(db_path)
    quarantine = load_quarantine(db_path)
    if row_id not in quarantine.entries:
        return None
    qe = quarantine.entries.pop(row_id)
    db = EnvelopeJsonStorage(db_path)  # a broken database stops here, with nothing written
    aliases = rekey.load_aliases(db_path, canonical.records)
    kept = rekey.resolve(rekey.linked_rows(db_path).get(row_id), canonical.records, aliases)
    proposal = rekey.resolve(qe.candidate_canonical_id, canonical.records, aliases)
    if kept is None or kept == proposal \
            or row_id not in canonical.records[kept].members:
        kept = None
    left = [cid for cid, record in canonical.records.items()
            if cid != kept and row_id in record.members]
    for cid in left:
        canonical.records[cid].members.remove(row_id)

    url = _build_row_id_index(db).get(row_id)
    with writing(db_path):
        target_id = kept
        if target_id is None:
            base = qe.proposed_signals or Signals()
            salted = f"{signal_hash(base)}|{secrets.token_hex(8)}"
            target_id = hashlib.sha1(salted.encode()).hexdigest()
            canonical.records[target_id] = CanonicalRecord(
                canonical_id=target_id, signals=base, members=[row_id])
            rekey.note_opaque(db_path, target_id, base)
            rekey.hold(db_path, {row_id: target_id})

        decisions = _decisions(qe, target_id)
        # Sidecars first, envelope last (see canonicalize() contract).
        save_canonical(db_path, canonical)
        if decisions:
            rekey.save_aliases(db_path, {**aliases, **decisions})
        save_quarantine(db_path, quarantine)
        if url is not None:
            _stamp(db, url, status="matched", canonical_id=target_id)
            db.store()
        else:
            LOG.warning("quarantine_reject: row_id %s not found in db", row_id)
    if left:
        LOG.warning("quarantine_reject: row %s left %s; to put it back: quarantine-resolve "
                    "--row-id %s --canonical-id <id>", row_id, ", ".join(left), row_id)
    return target_id, left


def _build_row_id_index(db: EnvelopeJsonStorage) -> Dict[str, str]:
    """Build a {row_id → url} index in a single O(n) pass.

    Used by quarantine_resolve/reject so they don't each pay O(n).
    """
    from media_archivist.models.canonical import stable_id
    from media_archivist.models.raw import Source
    index: Dict[str, str] = {}
    for url, row in db.items():
        try:
            s = Source(row.get("source"))
        except Exception:
            LOG.debug("_build_row_id_index: skipping row with unknown source at %s", url)
            continue
        index[stable_id(s, url)] = url
    return index
