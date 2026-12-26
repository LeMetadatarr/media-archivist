"""A file that cannot be read gives a message with its name, and a refused request saves nothing."""
from __future__ import annotations

import socket

import pytest

from media_archivist import collections, subscriptions
from media_archivist.cli import main
from media_archivist.snapshot import snapshot
from media_archivist.storage import BrokenFileError, EnvelopeJsonStorage


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise OSError("network blocked")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "db.json"
    db = EnvelopeJsonStorage(str(path))
    db["u"] = {"source": "bandcamp", "url": "u", "title": "A"}
    db.store()
    return path


def _cut(file):
    file.write_bytes(file.read_bytes()[:40])


def _client(path):
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    return TestClient(create_app(str(path)))


@pytest.mark.parametrize("name", ["db.json", "db.subscriptions.json"])
def test_a_first_start_names_the_broken_file(path, name):
    subscriptions.add_subscription(str(path), "https://www.youtube.com/@name")
    broken = path.with_name(name)
    _cut(broken)
    with pytest.raises(BrokenFileError, match=name.replace(".", r"\.") + " cannot be read"):
        with _client(path):
            pass
    assert not list(path.parent.glob("*.broken*"))


def test_snapshot_refuses_a_broken_database(path):
    _cut(path)
    with pytest.raises(BrokenFileError):
        snapshot(str(path))
    assert not list(path.parent.glob(".snapshots/*"))


@pytest.mark.parametrize("url", ["/ui/collections", "/collections"])
def test_a_refused_collection_request_saves_nothing(path, url):
    collections.add_collection(str(path), "kept")
    with _client(path) as client:
        _cut(path)
        add = {"data": {"name": "new"}} if url.startswith("/ui") else {"json": {"name": "new"}}
        remove = ({"data": {"name": "kept"}} if url.startswith("/ui")
                  else {"json": {"name": "kept"}})
        assert client.post(url, **add).status_code == 409
        assert client.request("DELETE", url, **remove).status_code == 409
    assert [c.name for c in collections.list_collections(str(path))] == ["kept"]


@pytest.mark.parametrize("ok, status", [(True, 0), (False, 1)])
def test_sync_subscriptions_exits_with_the_result(path, monkeypatch, ok, status):
    result = subscriptions.SyncResult(url="u", backend="rss", ok=ok, error=None if ok else "no")
    monkeypatch.setattr(subscriptions, "sync_all", lambda *args, **kwargs: [result])
    assert main(["sync-subscriptions", "--db-file", str(path)]) == status
