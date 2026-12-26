"""Collection requests at the same time all stay, and a broken file answers 409."""
from __future__ import annotations

import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

from media_archivist import collections
from media_archivist.cli import main
from media_archivist.server.app import create_app
from media_archivist.storage import EnvelopeJsonStorage, writing

NAMES = [f"n{i}" for i in range(24)]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    connect = socket.socket.connect

    def blocked(sock, address):
        if sock.family == socket.AF_UNIX:  # the server's own loop
            return connect(sock, address)
        raise OSError("network blocked")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db["u"] = {"source": "bandcamp", "url": "u", "title": "A"}
    db.store()
    return path


def _together(calls):
    threads = [threading.Thread(target=call) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


@pytest.fixture
def slow_read(monkeypatch):
    """Hold each read open, so that requests overlap."""
    load = collections.load_collections
    gate = threading.Barrier(2)

    def read(db_path):
        sidecar = load(db_path)
        try:
            gate.wait(timeout=0.05)
        except threading.BrokenBarrierError:
            gate.reset()
        return sidecar

    monkeypatch.setattr(collections, "load_collections", read)


def test_adds_at_the_same_time_all_stay(path, slow_read):
    _together([lambda name=name: collections.add_collection(path, name) for name in NAMES])

    assert sorted(c.name for c in collections.list_collections(path)) == sorted(NAMES)


def test_removes_at_the_same_time_all_happen(path, slow_read):
    for name in NAMES:
        collections.add_collection(path, name)

    _together([lambda name=name: collections.remove_collection(path, name) for name in NAMES])

    assert collections.list_collections(path) == []


@pytest.mark.parametrize("method, url, body", [
    ("POST", "/collections", {"json": {"name": "z"}}),
    ("GET", "/collections", {}),
    ("DELETE", "/collections", {"json": {"name": "z"}}),
    ("POST", "/ui/collections", {"data": {"name": "z"}}),
])
def test_a_broken_collections_file_answers_409(path, method, url, body):
    with open(path.replace(".json", ".collections.json"), "w") as file:
        file.write('{"half')

    with TestClient(create_app(path)) as client:
        assert client.request(method, url, **body).status_code == 409


@pytest.mark.parametrize("method, url, body", [
    ("POST", "/collections", {"json": {"name": "z"}}),
    ("DELETE", "/collections", {"json": {"name": "z"}}),
    ("POST", "/ui/collections", {"data": {"name": "z"}}),
])
def test_other_routes_answer_while_changes_wait(path, method, url, body):
    with TestClient(create_app(path)) as client:
        waiting = [threading.Thread(target=client.request, args=(method, url), kwargs=body)
                   for _ in range(45)]
        answered = []
        others = [threading.Thread(target=lambda u=u: answered.append(client.get(u).status_code))
                  for u in ("/stats", "/entries")]
        with writing(path.replace(".json", ".collections.json")):
            for thread in waiting:
                thread.start()
            time.sleep(0.5)  # they all wait
            for thread in others:
                thread.start()
            for thread in others:
                thread.join(timeout=10)
            in_time = list(answered)
        for thread in waiting + others:
            thread.join(timeout=90)
    assert in_time == [200, 200]


def test_a_missing_folder_logs_nothing(tmp_path, caplog):
    path = str(tmp_path / "later" / "db.json")

    assert not collections.remove_collection(path, "z")
    collections.add_collection(path, "z")

    assert [c.name for c in collections.list_collections(path)] == ["z"]
    assert not [r for r in caplog.records if "lock" in r.getMessage()]


def test_a_remove_with_no_collections_makes_nothing(tmp_path, capsys):
    path = str(tmp_path / "mistyped" / "db.json")

    assert main(["collection-remove", "z", "--db-file", path]) == 1

    assert not list(tmp_path.iterdir())


def test_a_remove_below_a_folder_that_cannot_be_written_ends_without_a_traceback(tmp_path):
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o500)
    try:
        assert main(["collection-remove", "z", "--db-file", str(closed / "x" / "db.json")]) == 1
    finally:
        closed.chmod(0o700)
