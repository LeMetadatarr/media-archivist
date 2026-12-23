"""The Internet Archive backend, against saved archive.org replies."""
import gzip
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from media_archivist import ia
from media_archivist.ia import IAArchivist

FIXTURES = Path(__file__).parent / "fixtures" / "ia"
ITEM = "BettyBoop-IHeared1932"
DOWNLOAD = f"https://archive.org/download/{ITEM}/"


def _page(number):
    return gzip.decompress((FIXTURES / f"prelinger_page{number}.json.gz").read_bytes())


def _reply(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


def _serve(monkeypatch, answer):
    """Answer every HTTP request of requests with ``answer(url) -> (status, body)``."""
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kwargs: _reply(*answer(request.url)))


def _archive(tmp_path):
    return IAArchivist(db_path=str(tmp_path / "ia.json"))


def test_the_backend_does_not_need_internetarchive(monkeypatch):
    monkeypatch.setitem(sys.modules, "internetarchive", None)
    monkeypatch.delitem(sys.modules, "media_archivist.ia")
    import media_archivist.ia  # noqa: F401


def test_an_item_gives_the_same_record(monkeypatch, tmp_path):
    body = (FIXTURES / f"item_{ITEM}.json").read_bytes()
    _serve(monkeypatch, lambda url: (200, body))
    archive = _archive(tmp_path)
    archive.archive_item(ITEM)
    entry = archive.db[ITEM]
    assert entry["title"] == "betty boop - I heared (1932)."
    assert entry["url"] == f"https://archive.org/details/{ITEM}"
    assert entry["collection"] == ["classic_cartoons", "animationandcartoons"]
    assert entry["tags"] == ["(betty boop) (max fleischer) (funny) (cartoons)"]
    assert entry["streams"] == [DOWNLOAD + f"{ITEM}..ogv", DOWNLOAD + f"{ITEM}._512kb.mp4"]


def test_a_collection_of_two_pages_gives_every_member(monkeypatch, tmp_path):
    pages = [_page(1), _page(2)]
    _serve(monkeypatch, lambda url: (200, pages["cursor=" in url]))
    archive = _archive(tmp_path)
    asked = []
    monkeypatch.setattr(archive, "archive_item", asked.append)
    archive.archive_collection("prelinger")
    expected = [item["identifier"] for page in pages for item in json.loads(page)["items"]]
    assert len(expected) == len(set(expected)) == 10604
    assert asked == expected


@pytest.mark.parametrize("second", [
    (503, b"<html>busy</html>"),
    (200, b'{"error": "the search failed"}'),
    (200, b'{"items": [], "total": 10604}'),
    "the first page again",
], ids=["503", "error", "short", "repeated"])
def test_a_failed_page_raises(monkeypatch, tmp_path, second):
    first = (200, _page(1))
    if second == "the first page again":
        second = first
    _serve(monkeypatch, lambda url: second if "cursor=" in url else first)
    archive = _archive(tmp_path)
    monkeypatch.setattr(archive, "archive_item", lambda item_id: None)
    with pytest.raises((RuntimeError, requests.HTTPError)):
        archive.archive_collection("prelinger")


def test_a_failed_first_request_raises(monkeypatch, tmp_path):
    _serve(monkeypatch, lambda url: (503, b'{"items": [], "total": 0}'))
    archive = _archive(tmp_path)
    with pytest.raises(requests.HTTPError):
        archive.archive("prelinger")


MEMBERS = [f"item{n:02}" for n in range(30)]


@pytest.fixture
def site(monkeypatch):
    """A local archive.org with a collection of 30 items on 3 search pages.

    ``site.faults`` maps a path or a page to one failure: an HTTP status, or
    ``"cut"`` for a connection that closes without a reply. Items in
    ``site.gone`` answer ``{}``.
    """
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def fail(self, key):
            fault = server.faults.pop(key, None)
            if fault == "cut":
                self.close_connection = True
            elif fault:
                self.send(fault, {})
            return fault is not None

        def do_POST(self):
            page = int(parse_qs(urlsplit(self.path).query).get("cursor", ["0"])[0])
            if self.fail(f"page{page + 1}"):
                return
            data = {"total": 30, "items": [{"identifier": i} for i in MEMBERS[page * 10:page * 10 + 10]]}
            if page < 2:
                data["cursor"] = str(page + 1)
            self.send(200, data)

        def do_GET(self):
            name = self.path.rsplit("/", 1)[1]
            if self.fail(name):
                return
            if name == "films":
                self.send(200, {"metadata": {"mediatype": "collection"}})
            elif name in server.gone:
                self.send(200, {})
            else:
                self.send(200, {"metadata": {"title": name, "collection": ["films"]},
                                "files": [{"name": "a.mp4", "format": "h.264"}]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.faults, server.gone = {}, set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(ia, "METADATA_URL", base + "/metadata/")
    monkeypatch.setattr(ia, "SCRAPE_URL", base + "/scrape")
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("faults", [
    {"page1": 503}, {"page2": 503}, {"item07": 503}, {"item07": "cut"},
], ids=["503 page 1", "503 page 2", "503 item", "cut item"])
def test_one_failed_request_is_retried(site, tmp_path, faults):
    site.faults.update(faults)
    archive = _archive(tmp_path)
    archive.archive("films")
    assert sorted(archive.db.keys()) == MEMBERS
    assert not site.faults


def test_an_item_without_metadata_does_not_stop_the_collection(site, monkeypatch, tmp_path):
    site.gone.add("item07")
    archive = _archive(tmp_path)
    errors = []
    monkeypatch.setattr(archive.log, "error", lambda message, *args: errors.append(message % args))
    archive.archive("films")
    assert sorted(archive.db.keys()) == [i for i in MEMBERS if i != "item07"]
    assert errors == ["1 items of films failed, no metadata: item07"]
