from __future__ import annotations

import logging
import threading
from functools import cached_property
from typing import Any, Callable, Dict, Iterator, List, Optional
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.auth import AuthBase
from urllib3.util.retry import Retry

from media_archivist.base import JsonArchivist
from media_archivist.ia_config import IAConfig, is_archive_org, load_config


LOG = logging.getLogger(__name__)


class _NoMetadata(Exception):
    """archive.org answers ``{}`` for an item: it is gone or hidden."""


class _Stopped(Exception):
    """The stop event was set while a request waited to be tried again."""


class _StoppableRetry(Retry):
    """A ``Retry`` whose waits end when ``wait`` returns true."""

    def __init__(self, *args: Any, wait: Callable[[float], bool], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.wait = wait

    def new(self, **kwargs: Any) -> "_StoppableRetry":
        return super().new(wait=self.wait, **kwargs)

    def sleep(self, response: Any = None) -> None:
        delay = None
        if response is not None and self.respect_retry_after_header:
            delay = self.get_retry_after(response)
        if self.wait(self.get_backoff_time() if delay is None else delay):
            raise _Stopped


class _LowAuth(AuthBase):
    """The ``LOW`` authorization of archive.org, for its hosts over https only."""

    def __init__(self, access: str, secret: str) -> None:
        self._header = f"LOW {access}:{secret}"

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        url = urlsplit(request.url)
        host = url.hostname or ""
        if url.scheme == "https" and is_archive_org(host):
            request.headers["Authorization"] = self._header
        return request


class _Session(requests.Session):
    def rebuild_auth(self, prepared_request, response) -> None:
        # requests drops the header when a redirect changes the host, also
        # from one archive.org host to another
        prepared_request.headers.pop("Authorization", None)
        if self.auth:
            self.auth(prepared_request)
        else:
            super().rebuild_auth(prepared_request, response)


def _session(config: IAConfig, wait: Callable[[float], bool]) -> requests.Session:
    session = _Session()
    if config.access and config.secret:
        session.auth = _LowAuth(config.access, config.secret)
    for name, (value, domain, path) in config.cookies.items():
        session.cookies.set(name, value, domain=domain, path=path, secure=True)
    if (session.auth or config.cookies) \
            and not is_archive_org(urlsplit(config.base_url).hostname or ""):
        LOG.warning("The host setting %s is not archive.org: the saved login is not sent to it",
                    config.host)
    if config.user_agent_suffix:
        session.headers["User-Agent"] += f" {config.user_agent_suffix}"

    def adapter(tries: int) -> HTTPAdapter:
        return HTTPAdapter(max_retries=_StoppableRetry(
            total=tries, connect=tries, read=tries, backoff_factor=1,
            status_forcelist=(429, 500, 501, 502, 503, 504), raise_on_status=False,
            allowed_methods=("GET", "POST"), wait=wait))

    # an item is tried 3 more times and a search page 5 more times
    session.mount(f"{config.base_url}/", adapter(3))
    session.mount(f"{config.base_url}/services/search/", adapter(5))
    return session


def _answer(response: requests.Response) -> Dict[str, Any]:
    """The JSON of an archive.org reply. A failed request raises."""
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise RuntimeError(f"archive.org: {data['error']}")
    return data


def _collection_members(session: requests.Session, url: str, name: str) -> Iterator[str]:
    """The identifier of every member of a collection, page by page.

    Raises when the pages do not add up to the total that the search reports.
    """
    # 10000 is the page size that the search is known to page correctly with
    params: Dict[str, Any] = {"q": f"collection:{name}", "count": 10000}
    total = None
    seen = 0
    while True:
        data = _answer(session.post(url, params=params, timeout=300))
        if total is None:
            total = data["total"]
        for item in data["items"]:
            seen += 1
            yield item["identifier"]
        cursor = data.get("cursor")
        if not cursor:
            break
        if cursor == params.get("cursor"):
            raise RuntimeError(f"archive.org repeats a page of {name!r}")
        params["cursor"] = cursor
    if seen != total:
        raise RuntimeError(f"archive.org listed {seen} of {total} members of {name!r}")


class IAArchivist(JsonArchivist):
    """Index Internet Archive items and collections into a JSON-backed DB."""

    url_hosts = ("archive.org",)
    sources = ("internet_archive",)

    VALID_FORMATS = ["MPEG2", "Ogg Video", "512Kb MPEG4", "h.264"]

    def __init__(self, *args: Any, stop_event: Optional[threading.Event] = None,
                 **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stop_event = stop_event or threading.Event()

    @cached_property
    def config(self) -> IAConfig:
        return load_config()

    @cached_property
    def session(self) -> requests.Session:
        return _session(self.config, lambda delay: self.stop_event.wait(delay))

    def _request_metadata(self, identifier: str) -> requests.Response:
        url = f"{self.config.base_url}/metadata/{identifier}"
        return self.session.get(url, timeout=12)

    def archive(self, identifier: str) -> None:
        """Detect item-vs-collection via the IA metadata API, not exception flow.

        Setting ``stop_event`` ends the run.
        """
        try:
            response = self._request_metadata(identifier)
            try:
                reply = response.json()
            except ValueError:
                response.raise_for_status()
                raise
            if not response.ok or "error" in reply:
                # a JSON error reply says nothing about the identifier: it can
                # still be a collection with members
                self.log.warning("Metadata of %s failed: %s", identifier, reply)
                if not self.archive_collection(identifier):
                    response.raise_for_status()
                    raise RuntimeError(f"archive.org: {reply['error']}")
                return
            m = reply.get("metadata") or {}
            if m.get("mediatype") == "collection":
                self.archive_collection(identifier)
            elif m:
                self.archive_item(identifier)
            else:
                self.archive_collection(identifier)
        except _Stopped:
            self.log.info("Stopped while waiting for archive.org")

    def bootstrap_from_url(self, url: str) -> None:
        self.log.info("Bootstrapping database from: %s", url)
        self.db.update(requests.get(url, timeout=30).json())
        self.db.store()

    def archive_item(self, item_id: str) -> None:
        meta = _answer(self._request_metadata(item_id))
        if "metadata" not in meta:
            raise _NoMetadata(item_id)
        m = meta["metadata"]

        tags: List[str] = []
        subject = m.get("subject")
        if isinstance(subject, str):
            tags += subject.split(";")
        elif isinstance(subject, list):
            tags += subject

        title = m["title"]
        if isinstance(title, list):
            title = title[0]

        from media_archivist.models import RawIAEntry

        download = f"{self.config.base_url}/download/{item_id}"
        streams: List[str] = []
        images: List[str] = []
        for f in meta["files"]:
            if f["format"] in self.VALID_FORMATS:
                streams.append(f"{download}/{f['name']}")
            elif f["format"] == "PNG":
                images.append(f"{download}/{f['name']}")

        if not streams:
            return

        title_l = title.lower()
        if any(k.lower() in title_l for k in self.blacklisted_kwords):
            return
        if self.required_kwords and not all(k.lower() in title_l for k in self.required_kwords):
            return

        # IA item URL — used as the canonical entry URL.
        item_url = f"https://archive.org/details/{item_id}"
        entry = RawIAEntry(
            url=item_url,
            title=title,
            tags=tags,
            collection=m["collection"],
            duration=m.get("runtime"),
            streams=streams,
            images=images,
        )
        self.log.info("Parsing video %s", title)
        # Key by IA identifier (legacy) but store the validated payload.
        self.db[item_id] = entry.model_dump(mode="json")
        self.db.store()

    def archive_collection(self, collection_name: str) -> int:
        """Archive the members of a collection. Returns how many it listed."""
        from media_archivist.progress import progress
        failed: List[str] = []
        listed = 0
        members = _collection_members(
            self.session, f"{self.config.base_url}/services/search/v1/scrape", collection_name)
        for item_id in progress(members, desc=f"collection {collection_name}", unit="item"):
            listed += 1
            if self.stop_event.is_set():
                break
            if item_id not in self.db:
                try:
                    self.archive_item(item_id)
                except _NoMetadata:
                    self.log.warning("No metadata for %s", item_id)
                    failed.append(item_id)
        if failed:
            self.log.error("%d items of %s failed, no metadata: %s",
                           len(failed), collection_name, ", ".join(failed))
        return listed
