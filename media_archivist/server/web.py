# SPDX-License-Identifier: Apache-2.0
"""Server-rendered htmx WebUI — mounted onto the same FastAPI app as the
JSON API in :mod:`media_archivist.server.routes`.

All pages extend ``base.html``; htmx swaps are served by dedicated
``/ui/...`` fragment routes returning partial templates (no base layout).
"""
from __future__ import annotations

import asyncio
import logging
import re
from functools import partial
from pathlib import Path
from typing import Annotated, List, Optional
from urllib.parse import urlsplit

from media_archivist.canonicalize import (
    canonicalize as run_canonicalize,
    load_quarantine,
    quarantine_resolve,
    reject_proposal,
    render_conflict,
)
from media_archivist import rekey
from media_archivist.storage import check_database
from media_archivist.rekey import held_rows
from media_archivist.index import Index, WhereError, parse_sort
from media_archivist.models.api import (
    ArchiveRequest,
    DownloadRequest,
    ProviderInfo,
    QuarantineConflict,
)
from media_archivist.providers import all_providers
from media_archivist.server.routes import write_records
from media_archivist.version import __version__

from fastapi import Form, Query, Request
from fastapi.responses import HTMLResponse

LOG = logging.getLogger("media_archivist.server.web")


# Video containers commonly served straight from Internet Archive items —
# anything else falls back to an <audio> element.
_IA_VIDEO_EXTS = {"mp4", "webm", "ogv", "ogg", "mov", "m4v"}

_YOUTUBE_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/)"
    r"|music\.youtube\.com/watch\?v=)([A-Za-z0-9_-]{11})"
)
_BARE_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _stream_kind(entry) -> Optional[str]:
    """"audio"/"video"/None — how to render ``entry.stream`` inline."""
    if not entry.stream:
        return None
    source = getattr(entry.source, "value", entry.source)
    if source in ("bandcamp", "soundcloud"):
        return "audio"
    if source == "internet_archive":
        path = entry.stream.split("?", 1)[0].split("#", 1)[0]
        name = path.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        return "video" if (not ext or ext in _IA_VIDEO_EXTS) else "audio"
    return None


def _kind_for_ext(ext: Optional[str]) -> str:
    """"audio"/"video" for a resolved-stream file extension (defaults video)."""
    if ext and ext.lower() not in _IA_VIDEO_EXTS:
        return "audio"
    return "video"


def _youtube_id(entry) -> Optional[str]:
    """Derive the 11-char YouTube video id, or ``None`` if it can't be found."""
    raw = entry.raw if isinstance(entry.raw, dict) else {}
    vid = raw.get("videoId")
    if isinstance(vid, str) and _BARE_YOUTUBE_ID_RE.match(vid):
        return vid
    m = _YOUTUBE_ID_RE.search(entry.url or "")
    return m.group(1) if m else None


def _providers_payload():
    registry = all_providers()
    infos: List[ProviderInfo] = []
    for name, p in sorted(registry.items()):
        try:
            avail = bool(p.is_available())
        except Exception:
            avail = False
        infos.append(ProviderInfo(
            name=name,
            available=avail,
            media=sorted(getattr(m, "value", str(m)) for m in (p.media or set())),
            modality=sorted(getattr(m, "value", str(m)) for m in (getattr(p, "modality", set()) or set())),
            genre_filter=sorted(p.genre_filter or set()),
        ))
    return infos


def register_web(app, *, db_path: str, templates, scheduler) -> None:
    def _render(request: Request, name: str, *, status_code: int = 200, **extra):
        root_path = request.scope.get("root_path", "")
        context = {"root_path": root_path, "version": __version__, **extra}
        return templates.TemplateResponse(
            request, name, context, status_code=status_code
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        idx = Index(db_path)
        from media_archivist.canonicalize import load_canonical
        canonical_n = quarantined_n = 0
        try:
            canonical_n = load_canonical(db_path).count()
            quarantined_n = len(load_quarantine(db_path).entries)
        except Exception:
            pass
        stats = {
            "total": len(idx),
            "source_mix": dict(idx.meta.source_mix),
            "canonical_records": canonical_n,
            "quarantined": quarantined_n,
        }
        infos = _providers_payload()
        providers = {"total": len(infos), "active": sum(1 for i in infos if i.available)}
        return _render(request, "dashboard.html", active="dashboard",
                       stats=stats, providers=providers)

    @app.get("/ui/health-dot", response_class=HTMLResponse)
    def health_dot(request: Request):
        try:
            idx = Index(db_path)
            len(idx.meta.source_mix)
            healthy = True
        except Exception:
            healthy = False
        return _render(request, "fragments/health_dot.html", healthy=healthy)

    @app.get("/ui/entries", response_class=HTMLResponse)
    def entries_page(request: Request):
        return _render(request, "entries.html", active="entries")

    def _query_entries(source, where, grep, has_stream, explicit, limit, offset,
                       sort_key="added", descending=False):
        idx = Index(db_path)
        entries = idx.to_list(
            source=source or None, where=where or None, grep=grep or None,
            has_stream=has_stream, explicit=explicit, limit=limit, offset=offset,
            sort_key=sort_key, descending=descending,
        )
        total = idx.count(
            source=source or None, where=where or None, grep=grep or None,
            has_stream=has_stream, explicit=explicit,
        )
        return entries, total

    # Default page size for the WebUI table -- deliberately smaller than the
    # API default (100) so 10k+ libraries are actually paged in the browser
    # instead of rendering one giant table.
    _UI_PAGE_SIZE = 50

    # (sortKey, column heading) of the entries table, in column order;
    # None marks a column that does not sort.
    _SORT_COLUMNS = [("title", "Title"), ("source", "Source"), ("artist", "Artist"),
                     ("duration", "Duration"), ("published", "Published"), (None, "Stream")]

    @app.get("/ui/entries/table", response_class=HTMLResponse)
    def entries_table(
        request: Request,
        source: Optional[str] = None,
        where: Optional[str] = None,
        grep: Optional[str] = None,
        has_stream: Optional[bool] = None,
        explicit: Optional[bool] = None,
        limit: int = Query(default=_UI_PAGE_SIZE, ge=1, le=10_000),
        offset: int = Query(default=0, ge=0),
        sort_key: Optional[str] = Query(default=None, alias="sortKey"),
        sort_direction: Optional[str] = Query(default=None, alias="sortDirection"),
    ):
        try:
            key, descending = parse_sort(sort_key or None, sort_direction or None)
        except ValueError as e:
            return _render(request, "fragments/entries_table.html", error=str(e))
        try:
            entries, total = _query_entries(
                source, where, grep, has_stream, explicit, limit, offset,
                key, descending,
            )
        except WhereError as e:
            # 200, not 400: htmx does not swap 4xx bodies by default, so a
            # non-2xx response here would leave the table silently stale
            # instead of showing the user their DSL mistake.
            return _render(request, "fragments/entries_table.html",
                           error=f"where: {e}")
        # Clamp offset display math -- offset itself is already ge=0 via
        # Query(), and an offset past total simply yields an empty page.
        offset = max(0, offset)
        showing_from = min(offset + 1, total) if total else 0
        showing_to = min(offset + len(entries), total)
        prev_offset = max(0, offset - limit)
        next_offset = offset + limit
        has_prev = offset > 0
        has_next = next_offset < total
        return _render(
            request, "fragments/entries_table.html",
            entries=entries, total=total, limit=limit, offset=offset,
            showing_from=showing_from, showing_to=showing_to,
            prev_offset=prev_offset, next_offset=next_offset,
            has_prev=has_prev, has_next=has_next,
            source=source, where=where, grep=grep,
            has_stream=has_stream, explicit=explicit,
            sort_key=key, sort_direction="descending" if descending else "ascending",
            sort_columns=_SORT_COLUMNS,
        )

    @app.get("/ui/entries/{entry_id}", response_class=HTMLResponse)
    def entry_detail(request: Request, entry_id: str):
        from media_archivist.server.routes import fill_youtube_metadata
        from media_archivist.streams import ytdlp_available

        idx = Index(db_path)
        for e in idx.view():
            if e.id == entry_id:
                e = fill_youtube_metadata(db_path, e)
                return _render(request, "fragments/entry_detail.html", entry=e,
                               stream_kind=_stream_kind(e), yt_id=_youtube_id(e),
                               ytdlp_available=ytdlp_available())
        return _render(request, "fragments/entry_detail.html",
                       error="entry not found", status_code=404)

    @app.post("/ui/entries/{entry_id}/download", response_class=HTMLResponse)
    def entry_download(request: Request, entry_id: str,
                       format: str = Form("")):
        from media_archivist import streams

        if not streams.ytdlp_available():
            return _render(request, "fragments/task_status.html",
                           error="yt-dlp is not available on this server "
                                 "— download is disabled", status_code=503)
        idx = Index(db_path)
        if idx.get(entry_id) is None:
            return _render(request, "fragments/task_status.html",
                           error="entry not found", status_code=404)
        try:
            task = scheduler.submit(DownloadRequest(
                entry_id=entry_id,
                **({"format": format.strip()} if format.strip() else {}),
            ))
        except ValueError as e:
            return _render(request, "fragments/task_status.html",
                           error=f"invalid format: {e}", status_code=422)
        except asyncio.QueueFull:
            return _render(request, "fragments/task_status.html",
                           error="download queue full", status_code=429)
        return _render(request, "fragments/task_status.html", task=task)

    @app.post("/ui/entries/{entry_id}/subtitles", response_class=HTMLResponse)
    async def entry_subtitles(request: Request, entry_id: str):
        from media_archivist import streams
        from media_archivist.subtitles import fetch_subtitles

        if not streams.ytdlp_available():
            return _render(request, "fragments/subtitles_status.html",
                           error="yt-dlp is not available on this server "
                                 "— subtitles are disabled", status_code=503)
        idx = Index(db_path)
        entry = idx.get(entry_id)
        if entry is None:
            return _render(request, "fragments/subtitles_status.html",
                           error="entry not found", status_code=404)
        result = await asyncio.to_thread(
            fetch_subtitles, entry, streams.default_download_dir(),
        )
        return _render(request, "fragments/subtitles_status.html", result=result)

    @app.get("/ui/entries/{entry_id}/player", response_class=HTMLResponse)
    def entry_player(request: Request, entry_id: str):
        idx = Index(db_path)
        for e in idx.view():
            if e.id == entry_id:
                return _render(request, "fragments/player_iframe.html",
                               entry=e, yt_id=_youtube_id(e))
        return _render(request, "fragments/player_iframe.html",
                       error="entry not found", status_code=404)

    @app.get("/ui/entries/{entry_id}/resolve", response_class=HTMLResponse)
    def entry_resolve(request: Request, entry_id: str):
        """yt-dlp-resolved direct stream — lazy, on-demand (never bulk).

        Used both by the "Play (yt-dlp)" affordance on YouTube-family
        entries and the "refresh stream" affordance on entries whose
        stored ``stream`` URL may have expired. Never raises — a
        resolve failure renders an inline error fragment with the
        Open-original link still available, matching the ``/strm``
        fallback contract (never break the caller with a 500).
        """
        from media_archivist import streams

        idx = Index(db_path)
        entry = None
        for e in idx.view():
            if e.id == entry_id:
                entry = e
                break
        if entry is None:
            return _render(request, "fragments/entry_resolve.html",
                           error="entry not found", status_code=404)

        target = entry.stream or entry.url
        try:
            resolved = streams.resolve_stream(target)
        except streams.StreamResolveError as exc:
            LOG.warning("resolve failed for entry %s (%s): %s", entry_id, target, exc)
            return _render(request, "fragments/entry_resolve.html",
                           entry=entry, resolve_error=str(exc))
        return _render(request, "fragments/entry_resolve.html",
                       entry=entry, resolved=resolved,
                       resolved_kind=_kind_for_ext(resolved.ext))

    @app.get("/ui/archive", response_class=HTMLResponse)
    def archive_page(request: Request):
        return _render(request, "archive.html", active="archive")

    @app.post("/ui/archive", response_class=HTMLResponse)
    def archive_submit(
        request: Request,
        url: str = Form(...),
        backend: Optional[str] = Form(None),
        require: str = Form(""),
        blacklist: str = Form(""),
        min_duration: int = Form(-1),
    ):
        req = ArchiveRequest(
            url=url,
            backend=backend or None,
            require=[s.strip() for s in require.split(",") if s.strip()],
            blacklist=[s.strip() for s in blacklist.split(",") if s.strip()],
            min_duration=min_duration,
        )
        try:
            task = scheduler.submit(req)
        except asyncio.QueueFull:
            return _render(request, "fragments/task_status.html",
                           error="archive queue full", status_code=429)
        return _render(request, "fragments/task_status.html", task=task)

    @app.get("/ui/tasks/{task_id}", response_class=HTMLResponse)
    def task_status(request: Request, task_id: str):
        task = scheduler.store.get(task_id)
        if task is None:
            return _render(request, "fragments/task_status.html",
                           error="task not found", status_code=404)
        return _render(request, "fragments/task_status.html", task=task)

    @app.get("/ui/quarantine", response_class=HTMLResponse)
    def quarantine_page(request: Request):
        return _render(request, "quarantine.html", active="quarantine")

    def _quarantine_entries():
        sidecar = load_quarantine(db_path)
        return [
            QuarantineConflict(
                row_id=qe.row_id,
                candidate_canonical_id=qe.candidate_canonical_id,
                conflicts=[render_conflict(c) for c in (qe.conflicts or [])],
            )
            for qe in sidecar.entries.values()
        ]

    @app.get("/ui/quarantine/list", response_class=HTMLResponse)
    def quarantine_list_fragment(request: Request):
        return _render(request, "fragments/quarantine_list.html",
                       entries=_quarantine_entries())

    def _quarantine_bulk(request: Request, row_ids: List[str], *, action: str,
                         wait: float):
        # Homelabbers hit hundreds of conflicts after a big canonicalize —
        # bulk accept/reject saves them from clicking each row individually.
        row_ids = [r for r in row_ids if r]
        if not row_ids:
            return _render(request, "fragments/quarantine_list.html",
                           entries=_quarantine_entries(),
                           bulk_note="Nothing selected — check one or more rows first.")
        done = skipped = waiting = 0
        left_lines, busy = [], ""
        for number, row_id in enumerate(row_ids):
            try:
                if action == "accept":
                    ok = quarantine_resolve(db_path, row_id, canonical_id=None, wait=wait)
                else:
                    result = reject_proposal(db_path, row_id, wait=wait)
                    ok = result is not None
                    if ok and result[1]:
                        left_lines.append(f"{row_id} left {', '.join(result[1])}")
            except (rekey.BusyError, rekey.BackupError) as error:
                waiting, busy = len(row_ids) - number, str(error)
                break
            wait = rekey.DECISION_WAIT_S  # each further row waits anew
            if ok:
                done += 1
            else:
                skipped += 1
        verb = "Accepted" if action == "accept" else "Rejected"
        summary = f"✓ {verb} {done}"
        if skipped:
            summary += f" · {skipped} already resolved or unknown"
        if left_lines:
            summary += (f" · {len(left_lines)} row{'s' if len(left_lines) > 1 else ''} "
                        "left a record")
        if waiting:
            summary += f" · {waiting} not decided: {busy}"
        return _render(request, "fragments/quarantine_list.html",
                       entries=_quarantine_entries(), bulk_note=summary,
                       bulk_left=left_lines)

    # NOTE: these literal "/bulk/..." routes must be registered *before*
    # the "/{row_id}/accept" and "/{row_id}/reject" routes below — FastAPI
    # (Starlette) matches path routes in registration order, and "bulk"
    # would otherwise be captured as a row_id by the single-row routes.
    @app.post("/ui/quarantine/bulk/accept", response_class=HTMLResponse)
    async def quarantine_bulk_accept_fragment(
        request: Request, row_ids: Annotated[List[str], Form()] = [],
    ):
        return await write_records(
            app, partial(_quarantine_bulk, request, row_ids, action="accept"))

    @app.post("/ui/quarantine/bulk/reject", response_class=HTMLResponse)
    async def quarantine_bulk_reject_fragment(
        request: Request, row_ids: Annotated[List[str], Form()] = [],
    ):
        return await write_records(
            app, partial(_quarantine_bulk, request, row_ids, action="reject"))

    def _accept_one(request: Request, row_id: str, *, wait: float):
        try:
            ok = quarantine_resolve(db_path, row_id, canonical_id=None, wait=wait)
        except (rekey.BusyError, rekey.BackupError) as error:
            # htmx shows a 200 only
            return _render(request, "fragments/quarantine_action.html",
                           row_id=row_id, outcome="error", message=f"Not accepted: {error}")
        if not ok:
            # Row already resolved/rejected by someone else — surface this
            # visibly instead of a silent no-op (htmx swaps 200s, not 404s).
            return _render(request, "fragments/quarantine_action.html",
                           row_id=row_id, outcome="error",
                           message="Not accepted — this row is no longer in quarantine "
                                    "(already resolved elsewhere).")
        return _render(request, "fragments/quarantine_action.html",
                       row_id=row_id, outcome="accepted",
                       message=f"Accepted as canon:{held_rows(db_path)[row_id]}")

    def _reject_one(request: Request, row_id: str, *, wait: float):
        try:
            done = reject_proposal(db_path, row_id, wait=wait)
        except (rekey.BusyError, rekey.BackupError) as error:
            return _render(request, "fragments/quarantine_action.html",
                           row_id=row_id, outcome="error", message=f"Not rejected: {error}")
        if done is None:
            return _render(request, "fragments/quarantine_action.html",
                           row_id=row_id, outcome="error",
                           message="Not rejected — this row is no longer in quarantine "
                                    "(already resolved elsewhere).")
        return _render(request, "fragments/quarantine_action.html",
                       row_id=row_id, outcome="rejected",
                       message=f"The row is in canon:{done[0]}"
                               + (f" and left canon:{', '.join(done[1])}" if done[1] else ""))

    @app.post("/ui/quarantine/{row_id}/accept", response_class=HTMLResponse)
    async def quarantine_accept_fragment(request: Request, row_id: str):
        return await write_records(app, partial(_accept_one, request, row_id))

    @app.post("/ui/quarantine/{row_id}/reject", response_class=HTMLResponse)
    async def quarantine_reject_fragment(request: Request, row_id: str):
        return await write_records(app, partial(_reject_one, request, row_id))

    # Same rationale as the JSON /health/streams cap (see routes.py) — a
    # scan must never block the UI on an unbounded library.
    _HEALTH_SCAN_LIMIT = 200

    def _stream_health_entries(source, where):
        from media_archivist import health as health_mod

        results = health_mod.check_library(
            db_path, source=source or None, where=where or None,
            limit=_HEALTH_SCAN_LIMIT,
        )
        counts = {"ok": 0, "dead": 0, "expired": 0, "no-stream": 0, "gone": 0}
        for r in results:
            counts[r.status] = counts.get(r.status, 0) + 1
        return results, counts

    @app.get("/ui/health", response_class=HTMLResponse)
    def health_page(request: Request):
        return _render(request, "health.html", active="health")

    @app.get("/ui/health/table", response_class=HTMLResponse)
    def health_table(request: Request, source: Optional[str] = None,
                     where: Optional[str] = None):
        from media_archivist.index import WhereError
        from media_archivist.streams import ytdlp_available

        try:
            results, counts = _stream_health_entries(source, where)
        except WhereError as e:
            # 200, not 400 — matches the entries_table convention: htmx
            # doesn't swap 4xx bodies, so a non-2xx here would leave the
            # table silently stale instead of showing the DSL mistake.
            return _render(request, "fragments/health_table.html",
                           error=f"where: {e}")
        unhealthy = [r for r in results if r.status in ("dead", "expired")]
        gone = [r for r in results if r.status == "gone"]
        return _render(
            request, "fragments/health_table.html",
            results=results, unhealthy=unhealthy, gone=gone, counts=counts,
            total=len(results), scan_limit=_HEALTH_SCAN_LIMIT,
            source=source, where=where, ytdlp_available=ytdlp_available(),
        )

    @app.post("/ui/health/{entry_id}/reresolve", response_class=HTMLResponse)
    def health_reresolve_fragment(request: Request, entry_id: str):
        from media_archivist import health as health_mod

        idx = Index(db_path)
        entry = idx.get(entry_id)
        if entry is None:
            return _render(request, "fragments/health_row_result.html",
                           entry_id=entry_id, error="entry not found",
                           status_code=404)
        result = health_mod.reresolve_entry(db_path, entry, dry_run=False)
        return _render(request, "fragments/health_row_result.html",
                       entry_id=entry_id, result=result)

    @app.post("/ui/health/reresolve-all", response_class=HTMLResponse)
    def health_reresolve_all_fragment(request: Request, source: Optional[str] = Form(None),
                                      where: Optional[str] = Form(None)):
        from media_archivist import health as health_mod

        results, _counts = _stream_health_entries(source, where)
        unhealthy = [r for r in results if r.status in ("dead", "expired")]
        idx = Index(db_path)
        done = failed = 0
        for r in unhealthy:
            entry = idx.get(r.entry_id)
            if entry is None:
                failed += 1
                continue
            outcome = health_mod.reresolve_entry(db_path, entry, dry_run=False)
            if outcome.ok:
                done += 1
            else:
                failed += 1
        bulk_note = f"✓ Re-resolved {done}"
        if failed:
            bulk_note += f" · {failed} failed"
        results, counts = _stream_health_entries(source, where)
        unhealthy = [r for r in results if r.status in ("dead", "expired")]
        gone = [r for r in results if r.status == "gone"]
        from media_archivist.streams import ytdlp_available
        return _render(
            request, "fragments/health_table.html",
            results=results, unhealthy=unhealthy, gone=gone, counts=counts,
            total=len(results), scan_limit=_HEALTH_SCAN_LIMIT,
            source=source, where=where, ytdlp_available=ytdlp_available(),
            bulk_note=bulk_note,
        )

    @app.post("/ui/health/{entry_id}/remove", response_class=HTMLResponse)
    def health_remove_fragment(request: Request, entry_id: str):
        """Explicit, opt-in row removal for a confirmed-``gone`` entry.

        Never triggered automatically — only by the curator clicking
        "Remove" next to a specific gone row in the health table.
        """
        from media_archivist import health as health_mod

        idx = Index(db_path)
        entry = idx.get(entry_id)
        if entry is None:
            return _render(request, "fragments/health_row_result.html",
                           entry_id=entry_id, error="entry not found",
                           status_code=404)
        removed = health_mod.remove_entry(db_path, entry)
        return _render(request, "fragments/health_row_result.html",
                       entry_id=entry_id, removed=removed,
                       removed_title=entry.title)

    @app.get("/ui/providers", response_class=HTMLResponse)
    def providers_page(request: Request):
        return _render(request, "providers.html", active="providers",
                       providers=_providers_payload())

    def _settings_context(request: Request, **extra):
        from media_archivist import plugins
        from media_archivist.settings import IP_FAMILIES, STATUS_CARDS, Settings

        return {"values": Settings(request.app.state.index).all(),
                "providers": plugins.known_names(), "ip_families": IP_FAMILIES,
                "status_cards": STATUS_CARDS, **extra}

    @app.get("/ui/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        return _render(request, "settings.html", active="settings",
                       **_settings_context(request))

    def _same_origin(request: Request) -> bool:
        """A browser form post comes from this site; other clients send neither header."""
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None:
            return fetch_site in ("same-origin", "none")
        origin = request.headers.get("origin")
        if origin is None:
            return True
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        return urlsplit(origin).netloc == host

    @app.post("/ui/settings", response_class=HTMLResponse)
    async def settings_save(request: Request):
        from media_archivist.settings import Settings

        if not _same_origin(request):
            return _render(request, "settings.html", active="settings", status_code=403,
                           **_settings_context(request, error="cross-site request refused"))
        form = await request.form()

        def number(name, convert):
            raw = form.get(name, "")
            if not isinstance(raw, str):
                raise ValueError(f"{name} must be a plain value, not a file")
            return convert(raw)

        try:
            changes = {
                "youtube_ip_family": form.get("youtube_ip_family"),
                "youtube_request_spacing": number("youtube_request_spacing", float),
                "download_concurrency": number("download_concurrency", int),
                "status_cards": form.get("status_cards"),
                "enabled_providers": form.getlist("enabled_providers"),
                "adult_export_providers": form.getlist("adult_export_providers"),
            }
            Settings(request.app.state.index).update(changes)
        except ValueError as e:
            return _render(request, "settings.html", active="settings", status_code=400,
                           **_settings_context(request, error=str(e)))
        return _render(request, "settings.html", active="settings",
                       **_settings_context(request, saved=True))

    @app.get("/ui/subscriptions", response_class=HTMLResponse)
    def subscriptions_page(request: Request):
        return _render(request, "subscriptions.html", active="subscriptions")

    def _subscriptions_payload(**extra):
        from media_archivist import subscriptions as subs_mod

        subs = subs_mod.list_subscriptions(db_path)
        return {"subscriptions": subs, **extra}

    @app.get("/ui/subscriptions/table", response_class=HTMLResponse)
    def subscriptions_table(request: Request):
        return _render(request, "fragments/subscriptions_table.html",
                       **_subscriptions_payload())

    @app.post("/ui/subscriptions", response_class=HTMLResponse)
    async def subscriptions_add_fragment(
        request: Request,
        url: str = Form(...),
        backend: Optional[str] = Form(None),
        label: Optional[str] = Form(None),
        auto_download: Optional[str] = Form(None),
    ):
        from media_archivist import subscriptions as subs_mod

        try:
            await write_records(app, partial(
                subs_mod.add_subscription, db_path, url, backend=backend or None,
                label=label or None, auto_download=bool(auto_download),
            ), "subscriptions")
        except ValueError as e:
            return _render(request, "fragments/subscriptions_table.html",
                           **_subscriptions_payload(error=str(e)))
        return _render(request, "fragments/subscriptions_table.html",
                       **_subscriptions_payload())

    @app.delete("/ui/subscriptions", response_class=HTMLResponse)
    async def subscriptions_remove_fragment(request: Request, url: str = Form(...)):
        from media_archivist import subscriptions as subs_mod

        ok = await write_records(app, partial(subs_mod.remove_subscription, db_path, url), "subscriptions")
        note = None if ok else f"No subscription found for {url}"
        return _render(request, "fragments/subscriptions_table.html",
                       **_subscriptions_payload(bulk_note=note))

    @app.post("/ui/subscriptions/sync", response_class=HTMLResponse)
    async def subscriptions_sync_fragment(request: Request,
                                           download: Optional[str] = Form(None)):
        from media_archivist import subscriptions as subs_mod

        # Network-bound per subscription — offload to a worker thread so it
        # doesn't block the event loop (same pattern as /ui/canonicalize).
        results = await asyncio.to_thread(
            subs_mod.sync_all, db_path, dry_run=False, download=bool(download),
        )
        ok = sum(1 for r in results if r.ok)
        failed = len(results) - ok
        added = sum(r.rows_added for r in results if r.ok)
        downloaded = sum(len(r.downloaded) for r in results if r.ok)
        note = f"✓ Synced {ok}/{len(results)} subscriptions · +{added} new rows"
        if downloaded:
            note += f" · {downloaded} downloaded"
        if failed:
            note += f" · {failed} failed"
        return _render(request, "fragments/subscriptions_table.html",
                       **_subscriptions_payload(bulk_note=note))

    @app.get("/ui/collections", response_class=HTMLResponse)
    def collections_page(request: Request):
        return _render(request, "collections.html", active="collections")

    def _collections_payload(**extra):
        from media_archivist import collections as coll_mod

        rows = []
        for c in coll_mod.list_collections(db_path):
            try:
                count = coll_mod.collection_count(db_path, c)
                error = None
            except WhereError as e:
                count = 0
                error = str(e)
            rows.append({"coll": c, "count": count, "error": error})
        return {"rows": rows, **extra}

    @app.get("/ui/collections/table", response_class=HTMLResponse)
    def collections_table(request: Request):
        return _render(request, "fragments/collections_table.html",
                       **_collections_payload())

    @app.post("/ui/collections", response_class=HTMLResponse)
    async def collections_add_fragment(
        request: Request,
        name: str = Form(...),
        source: Optional[str] = Form(None),
        where: Optional[str] = Form(None),
        grep: Optional[str] = Form(None),
        has_stream: Optional[bool] = Form(None),
        explicit: Optional[bool] = Form(None),
        description: Optional[str] = Form(None),
    ):
        from media_archivist import collections as coll_mod

        def add(wait: float):
            check_database(Path(db_path))  # a request that fails saves nothing
            try:
                coll_mod.add_collection(
                    db_path, name, source=source or None, where=where or None,
                    grep=grep or None, has_stream=has_stream, explicit=explicit,
                    description=description or None, wait=wait,
                )
            except (ValueError, WhereError) as e:
                return _render(request, "fragments/collections_table.html",
                               **_collections_payload(error=str(e)))
            return _render(request, "fragments/collections_table.html",
                           **_collections_payload())

        return await write_records(app, add, "collections")

    @app.delete("/ui/collections", response_class=HTMLResponse)
    async def collections_remove_fragment(request: Request, name: str = Form(...)):
        from media_archivist import collections as coll_mod

        def remove(wait: float):
            check_database(Path(db_path))
            ok = coll_mod.remove_collection(db_path, name, wait=wait)
            note = None if ok else f"No collection found named {name}"
            return _render(request, "fragments/collections_table.html",
                           **_collections_payload(bulk_note=note))

        return await write_records(app, remove, "collections")

    @app.get("/ui/collections/{name}/preview", response_class=HTMLResponse)
    def collections_preview_fragment(request: Request, name: str):
        from media_archivist import collections as coll_mod

        coll = coll_mod.get_collection(db_path, name)
        if coll is None:
            return _render(request, "fragments/collection_preview.html",
                           error="collection not found", status_code=404)
        try:
            entries = coll_mod.collection_entries(db_path, coll, limit=50)
        except WhereError as e:
            return _render(request, "fragments/collection_preview.html",
                           error=f"where: {e}")
        return _render(request, "fragments/collection_preview.html",
                       collection_name=name, entries=entries)

    @app.post("/ui/canonicalize", response_class=HTMLResponse)
    async def canonicalize_fragment(request: Request):
        try:
            canonical, quarantine, entities = await write_records(
                request.app, partial(run_canonicalize, db_path))
        except (rekey.BusyError, rekey.BackupError) as error:
            # htmx shows a 200 only
            return _render(request, "fragments/canonicalize_result.html", error=str(error))
        except ValueError as e:
            return _render(request, "fragments/canonicalize_result.html",
                           error=str(e), status_code=400)
        result = {
            "canonical_records": canonical.count(),
            "quarantined": len(quarantine.entries),
            "entities": len(entities.entities),
        }
        return _render(request, "fragments/canonicalize_result.html", result=result)
