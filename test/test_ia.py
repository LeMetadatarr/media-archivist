"""The Internet Archive backend, against saved archive.org replies."""
import gzip
import json
import sys
from pathlib import Path

import pytest
import requests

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


def test_a_503_is_reported_and_not_read_as_an_empty_collection(monkeypatch, tmp_path):
    _serve(monkeypatch, lambda url: (503, b'{"items": [], "total": 0}'))
    archive = _archive(tmp_path)
    called = []
    monkeypatch.setattr(archive, "archive_collection", called.append)
    reported = []
    monkeypatch.setattr(archive.log, "exception", lambda *args: reported.append(args))
    archive.archive("prelinger")
    assert called == [] and reported
