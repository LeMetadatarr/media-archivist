"""Two processes that change the subscriptions of one database lose nothing."""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from media_archivist import subscriptions
from media_archivist.cli import main
from media_archivist.storage import BusyError, writing

ROOT = str(Path(__file__).parent.parent)

# another process, with a slow read of the file, so that the two overlap
CHILD = """
import socket, sys, time
def blocked(*args, **kwargs):
    raise OSError("network blocked")
socket.socket.connect = socket.getaddrinfo = blocked
sys.path.insert(0, sys.argv[1])
from media_archivist import subscriptions as subs
load = subs.load_subscriptions
def slow(path):
    sidecar = load(path)
    time.sleep(0.02)
    return sidecar
subs.load_subscriptions = slow
for number in range(12):
    url = f"https://www.youtube.com/@{sys.argv[3]}{number}"
    if sys.argv[4] == "add":
        subs.add_subscription(sys.argv[2], url)
    else:
        assert subs.remove_subscription(sys.argv[2], url)
"""


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise OSError("network blocked")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


def _two_processes(path, action):
    children = [subprocess.Popen([sys.executable, "-c", CHILD, ROOT, path, name, action])
                for name in ("a", "b")]
    assert [child.wait(timeout=120) for child in children] == [0, 0]


def test_two_processes_keep_every_change(tmp_path):
    path = str(tmp_path / "db.json")

    _two_processes(path, "add")
    assert len(subscriptions.list_subscriptions(path)) == 24

    _two_processes(path, "remove")
    assert subscriptions.list_subscriptions(path) == []


def _held(path, call):
    """Run *call* in a thread while another writer holds the subscriptions."""
    errors = []

    def run():
        try:
            call()
        except Exception as error:
            errors.append(error)

    with writing(str(subscriptions._subscriptions_path(path))):
        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=30)
    return errors


@pytest.mark.parametrize("change", [
    lambda path: subscriptions.add_subscription(path, "https://www.youtube.com/@new", wait=0),
    lambda path: subscriptions.remove_subscription(path, "https://www.youtube.com/@x", wait=0),
], ids=["add", "remove"])
def test_a_change_waits_for_another_writer(tmp_path, change):
    path = str(tmp_path / "db.json")
    subscriptions.add_subscription(path, "https://www.youtube.com/@x")

    [error] = _held(path, lambda: change(path))

    assert isinstance(error, BusyError)


def test_no_lock_is_held_during_a_sync(tmp_path, monkeypatch):
    path = str(tmp_path / "db.json")
    url = "https://www.youtube.com/@x"
    subscriptions.add_subscription(path, url)

    def sync(db_path, sub, **kwargs):
        adding = threading.Thread(target=subscriptions.add_subscription,
                                  args=(db_path, "https://www.youtube.com/@during"),
                                  kwargs={"wait": 0})
        adding.start()
        adding.join(timeout=30)
        sub.last_synced_at = "2026-01-01T00:00:00+00:00"
        return subscriptions.SyncResult(url=sub.url, backend=sub.backend, ok=True)

    monkeypatch.setattr(subscriptions, "sync_subscription", sync)
    subscriptions.sync_all(path)

    stored = {s.url: s.last_synced_at for s in subscriptions.list_subscriptions(path)}
    assert stored == {url: "2026-01-01T00:00:00+00:00",
                      "https://www.youtube.com/@during": None}


@pytest.mark.parametrize("method, url, body", [
    ("POST", "/subscriptions", {"json": {"url": "https://www.youtube.com/@new"}}),
    ("DELETE", "/subscriptions", {"json": {"url": "https://www.youtube.com/@x"}}),
    ("POST", "/ui/subscriptions", {"data": {"url": "https://www.youtube.com/@new"}}),
    ("DELETE", "/ui/subscriptions", {"data": {"url": "https://www.youtube.com/@x"}}),
])
def test_another_route_answers_while_changes_wait(tmp_path, monkeypatch, method, url, body):
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    monkeypatch.undo()  # the server's own loop needs a socket pair; no route here goes out
    path = str(tmp_path / "db.json")
    with TestClient(create_app(path)) as client:
        waiting = [threading.Thread(target=client.request, args=(method, url), kwargs=body)
                   for _ in range(45)]
        answered = []
        other = threading.Thread(target=lambda: answered.append(client.get("/stats")))
        with writing(str(subscriptions._subscriptions_path(path))):
            for thread in waiting:
                thread.start()
            other.start()
            other.join(timeout=10)
            ok = bool(answered) and answered[0].status_code == 200
        for thread in waiting + [other]:
            thread.join(timeout=90)
    assert ok


def test_a_missing_folder_logs_nothing(tmp_path, caplog):
    path = str(tmp_path / "later" / "db.json")

    assert not subscriptions.remove_subscription(path, "https://www.youtube.com/@x")
    subscriptions.add_subscription(path, "https://www.youtube.com/@x")

    assert not [r for r in caplog.records if "lock" in r.getMessage()]


def test_a_broken_subscriptions_file_answers_409(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from media_archivist.server.app import create_app

    monkeypatch.undo()  # the server's own loop needs a socket pair; no route here goes out
    path = str(tmp_path / "db.json")
    with TestClient(create_app(path)) as client:
        (tmp_path / "db.subscriptions.json").write_text('{"half')
        answer = client.post("/subscriptions", json={"url": "https://www.youtube.com/@x"})
    assert answer.status_code == 409


def test_a_remove_with_no_subscriptions_makes_nothing(tmp_path):
    path = str(tmp_path / "mistyped" / "db.json")

    assert main(["unsubscribe", "https://www.youtube.com/@x", "--db-file", path]) == 1
    assert main(["sync-subscriptions", "--db-file", path]) == 0

    assert not list(tmp_path.iterdir())


def test_a_remove_below_a_folder_that_cannot_be_written_ends_without_a_traceback(tmp_path):
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o500)
    try:
        path = str(closed / "x" / "db.json")
        assert main(["unsubscribe", "https://www.youtube.com/@x", "--db-file", path]) == 1
    finally:
        closed.chmod(0o700)


def test_a_sync_that_cannot_store_its_state_goes_on(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "db.json")
    for name in ("a", "b"):
        subscriptions.add_subscription(path, f"https://www.youtube.com/@{name}")
    monkeypatch.setattr(subscriptions, "_STORE_WAIT_S", 0)
    monkeypatch.setattr(subscriptions, "sync_subscription",
                        lambda db_path, sub, **kwargs: subscriptions.SyncResult(
                            url=sub.url, backend=sub.backend, ok=True, rows_added=1))
    held, done = threading.Event(), threading.Event()

    def hold():
        with writing(str(subscriptions._subscriptions_path(path))):
            held.set()
            done.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(10)
        status = main(["sync-subscriptions", "--db-file", path])
    finally:
        done.set()
        holder.join()

    errors = [line for line in capsys.readouterr().err.splitlines() if line.startswith("error")]
    assert status == 1
    assert len(errors) == 2
    assert all("rows are saved" in line and "Nothing was written" not in line for line in errors)
