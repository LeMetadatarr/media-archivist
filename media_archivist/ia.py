from __future__ import annotations

from typing import Any, Dict, Iterator, List

import requests

from media_archivist.base import JsonArchivist

METADATA_URL = "https://archive.org/metadata/"
DOWNLOAD_URL = "https://archive.org/download/"
SCRAPE_URL = "https://archive.org/services/search/v1/scrape"


def _answer(response: requests.Response) -> Dict[str, Any]:
    """The JSON of an archive.org reply. A failed request raises."""
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise RuntimeError(f"archive.org: {data['error']}")
    return data


def _collection_members(name: str) -> Iterator[str]:
    """The identifier of every member of a collection, page by page.

    Raises when the pages do not add up to the total that the search reports.
    """
    # 10000 is the page size that the search is known to page correctly with
    params: Dict[str, Any] = {"q": f"collection:{name}", "count": 10000}
    total = None
    seen = 0
    while True:
        data = _answer(requests.post(SCRAPE_URL, params=params, timeout=300))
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

    def archive(self, identifier: str) -> None:
        """Detect item-vs-collection via the IA metadata API, not exception flow."""
        try:
            meta = _answer(requests.get(METADATA_URL + identifier, timeout=30))
        except Exception:
            self.log.exception("Failed to query IA metadata for %s", identifier)
            return

        m = meta.get("metadata") or {}
        if m.get("mediatype") == "collection":
            self.archive_collection(identifier)
        elif m:
            self.archive_item(identifier)
        else:
            self.archive_collection(identifier)

    def bootstrap_from_url(self, url: str) -> None:
        self.log.info("Bootstrapping database from: %s", url)
        self.db.update(requests.get(url, timeout=30).json())
        self.db.store()

    def archive_item(self, item_id: str) -> None:
        meta = _answer(requests.get(METADATA_URL + item_id, timeout=30))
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

        streams: List[str] = []
        images: List[str] = []
        for f in meta["files"]:
            if f["format"] in self.VALID_FORMATS:
                streams.append(f"{DOWNLOAD_URL}{item_id}/{f['name']}")
            elif f["format"] == "PNG":
                images.append(f"{DOWNLOAD_URL}{item_id}/{f['name']}")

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

    def archive_collection(self, collection_name: str) -> None:
        from media_archivist.progress import progress
        for item_id in progress(_collection_members(collection_name),
                                desc=f"collection {collection_name}", unit="item"):
            if item_id not in self.db:
                self.archive_item(item_id)
