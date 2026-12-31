"""Decisions of a person, one at a time and not during ``canonicalize``."""
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mediavocab.models.signals import Signals, signal_hash
from metadatarr.resolve.base import _REGISTRY, MetadataProvider, ProviderMatch, register

from media_archivist import canonicalize as _  # noqa: F401  (the function hides the module)
from media_archivist.models.canonical import stable_id
from media_archivist.models.canonical_record import QuarantineEntry
from media_archivist.models.raw import Source
from media_archivist.server import app as app_module
from media_archivist.server.app import create_app
from media_archivist.storage import EnvelopeJsonStorage

canon = sys.modules["media_archivist.canonicalize"]
rekey = sys.modules.get("media_archivist.rekey") or __import__("media_archivist.rekey").rekey


def _url(number):
    return f"https://a.bandcamp.com/track/{number}"


def _row(number):
    return stable_id(Source.BANDCAMP, _url(number))


def _add(path, number, title):
    db = EnvelopeJsonStorage(path)
    db[_url(number)] = {"source": "bandcamp", "url": _url(number), "title": title,
                        "artist": "A", "duration": 100}
    db.store()


class _Slow(MetadataProvider):
    """Stops at the title "slow" until the test lets it go on. It disagrees with
    the other rows once ``doubts`` is set, so a run leaves them in quarantine."""
    name = "slow-stub"
    media: set = set()
    started = threading.Event()
    go = threading.Event()
    doubts = False

    def is_available(self):
        return True

    def lookup(self, signals):
        if signals.title == "slow":
            self.started.set()
            self.go.wait(20)
        elif self.doubts:
            return ProviderMatch(provider=self.name, confidence=1.0,
                                 signals=Signals(title="Something else", artist="A"))
        return None


@pytest.fixture(autouse=True)
def provider():
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    register(_Slow())
    _Slow.started.clear()
    _Slow.go.clear()
    _Slow.doubts = False
    yield
    _Slow.go.set()
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _quarantined(tmp_path, count):
    """A database of *count* rows with a record each, all of them in quarantine."""
    path = str(tmp_path / "db.json")
    for number in range(count):
        _add(path, number, f"Track number {number}")
    canon.canonicalize(path)
    sidecar = canon.load_quarantine(path)
    for number in range(count):
        proposed = Signals(title=f"Other work {number}", artist="A")
        sidecar.entries[_row(number)] = QuarantineEntry(
            row_id=_row(number), candidate_canonical_id=signal_hash(proposed),
            proposed_signals=proposed)
    canon.save_quarantine(path, sidecar)
    return path


def _homes(path, number):
    records = canon.load_canonical(path).records
    return [cid for cid, record in records.items() if _row(number) in record.members]


def _stamp(path, number):
    return EnvelopeJsonStorage(path)[_url(number)]["_meta"]["canonical_id"]


@pytest.mark.parametrize("route", [
    "/quarantine/{}/reject", "/quarantine/{}/accept",
    "/ui/quarantine/{}/reject", "/ui/quarantine/{}/accept",
])
def test_decisions_at_the_same_time_are_all_kept(tmp_path, monkeypatch, route):
    path = _quarantined(tmp_path, 12)
    real = canon.load_quarantine

    def slow(db_path):
        loaded = real(db_path)
        time.sleep(0.02)  # the others read in this time
        return loaded

    with TestClient(create_app(path)) as client:
        monkeypatch.setattr(canon, "load_quarantine", slow)
        together, answers = threading.Barrier(12), []

        def decide(number):
            together.wait()
            answers.append(client.post(route.format(_row(number))).status_code)

        threads = [threading.Thread(target=decide, args=(n,)) for n in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert answers == [200] * 12
    assert not canon.load_quarantine(path).entries
    assert [len(_homes(path, n)) for n in range(12)] == [1] * 12
    assert len({_homes(path, n)[0] for n in range(12)}) == 12
    assert [_stamp(path, n) for n in range(12)] == [_homes(path, n)[0] for n in range(12)]


@contextmanager
def _long_run(client, path):
    """A run that stays in its provider until ``_Slow.go``; yields its thread."""
    _add(path, "slow", "slow")
    _Slow.doubts = True
    run = threading.Thread(target=lambda: client.post("/canonicalize", json={}))
    run.start()
    try:
        assert _Slow.started.wait(10)
        yield run
    finally:
        _Slow.go.set()  # a failed assertion must not leave the client waiting
        run.join()


def test_a_decision_during_a_long_run_is_refused_and_says_why(tmp_path, monkeypatch):
    path = _quarantined(tmp_path, 1)
    row = _row(0)
    with TestClient(create_app(path)) as client:
        monkeypatch.setattr(rekey, "DECISION_WAIT_S", 0.2, raising=False)
        with _long_run(client, path):
            for action in ("accept", "reject"):
                refused = client.post(f"/quarantine/{row}/{action}")
                assert refused.status_code == 409 and "canonicalize" in refused.json()["detail"]
                page = client.post(f"/ui/quarantine/{row}/{action}")
                assert page.status_code == 200 and "canonicalize" in page.text
                bulk = client.post(f"/ui/quarantine/bulk/{action}", data={"row_ids": [row]})
                assert bulk.status_code == 200 and "1 not decided" in bulk.text

        assert row in canon.load_quarantine(path).entries
        assert client.post(f"/quarantine/{row}/reject").status_code == 200
    assert row not in canon.load_quarantine(path).entries


def test_a_decision_waits_for_a_short_run_and_stays(tmp_path):
    path = _quarantined(tmp_path, 1)
    row, answers = _row(0), []
    with TestClient(create_app(path)) as client:
        decide = threading.Thread(
            target=lambda: answers.append(client.post(f"/quarantine/{row}/reject").status_code))
        with _long_run(client, path):
            decide.start()
            decide.join(1)
            assert decide.is_alive()
        decide.join()

    assert answers == [200] and row not in canon.load_quarantine(path).entries
    assert _homes(path, 0) == [_stamp(path, 0)]


def test_another_process_waits_for_the_run_too(tmp_path):
    path = _quarantined(tmp_path, 1)
    row = _row(0)
    command = [sys.executable, "-m", "media_archivist.cli", "quarantine-reject",
               "--db-file", path, "--row-id", row]
    with TestClient(create_app(path)) as client:
        with _long_run(client, path):
            other = subprocess.Popen(command, cwd=Path(__file__).parents[1])
            with pytest.raises(subprocess.TimeoutExpired):
                other.wait(5)
        assert other.wait(30) == 0

    assert row not in canon.load_quarantine(path).entries
    assert _homes(path, 0) == [_stamp(path, 0)]


@pytest.mark.parametrize("action", ["reject", "accept"])
def test_the_stamp_of_a_stopped_decision_is_corrected(tmp_path, monkeypatch, action):
    path = _quarantined(tmp_path, 1)
    old = _stamp(path, 0)

    def stop(self):
        raise OSError("stopped")

    with TestClient(create_app(path), raise_server_exceptions=False) as client:
        monkeypatch.setattr(EnvelopeJsonStorage, "store", stop)
        assert client.post(f"/quarantine/{_row(0)}/{action}").status_code == 500
        monkeypatch.undo()
        assert _stamp(path, 0) == old
        assert client.post("/canonicalize", json={}).status_code == 200

    assert _homes(path, 0) == [_stamp(path, 0)] != [old]


def test_waiting_decisions_leave_the_other_routes_free(tmp_path, monkeypatch):
    path = _quarantined(tmp_path, 1)
    row, answers = _row(0), []
    with TestClient(create_app(path)) as client:
        monkeypatch.setattr(rekey, "DECISION_WAIT_S", 4.0)
        waiting = [threading.Thread(target=lambda: answers.append(
            client.post(f"/quarantine/{row}/reject").status_code)) for _ in range(45)]
        with _long_run(client, path):
            began = time.monotonic()
            for thread in waiting:
                thread.start()
            time.sleep(1)
            asked = time.monotonic()
            assert client.get("/").status_code == 200
            page = time.monotonic() - asked
            for thread in waiting:
                thread.join()
            all_answered = time.monotonic() - began

    assert page < 2
    assert answers == [409] * 45
    assert all_answered < 8  # the wait for a place counts to the 4 seconds


def test_a_second_run_is_refused_during_a_long_one(tmp_path, monkeypatch):
    path = _quarantined(tmp_path, 1)
    answers = {}
    with TestClient(create_app(path)) as client:
        monkeypatch.setattr(rekey, "DECISION_WAIT_S", 0.2)

        def ask():
            answers["api"] = client.post("/canonicalize", json={})
            answers["page"] = client.post("/ui/canonicalize")

        second = threading.Thread(target=ask)
        with _long_run(client, path):
            second.start()
            second.join(5)
            refused_in_time = not second.is_alive()
        second.join()  # before the client closes
        assert refused_in_time

    assert answers["api"].status_code == 409 and "canonicalize" in answers["api"].json()["detail"]
    assert answers["page"].status_code == 200 and "canonicalize" in answers["page"].text


def test_a_dry_run_does_not_wait_for_a_run(tmp_path):
    path = _quarantined(tmp_path, 1)
    command = [sys.executable, "-m", "media_archivist.cli", "canonicalize",
               "--db-file", path, "--dry-run"]
    with TestClient(create_app(path)) as client, _long_run(client, path):
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        done = subprocess.run(command, cwd=Path(__file__).parents[1], timeout=20)
        assert done.returncode == 0
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("url, data", [
    ("/quarantine/{}/reject", None),
    ("/ui/quarantine/{}/reject", None),
    ("/ui/quarantine/bulk/reject", "row_ids"),
    ("/canonicalize", "json"),
    ("/ui/canonicalize", None),
])
def test_the_wait_for_a_place_has_the_same_limit(tmp_path, monkeypatch, url, data):
    monkeypatch.setattr(app_module, "WRITERS", 1)
    path = _quarantined(tmp_path, 1)
    row, answers = _row(0), []
    sent = {"row_ids": {"data": {"row_ids": [row]}}, "json": {"json": {}}, None: {}}[data]
    with TestClient(create_app(path)) as client:
        monkeypatch.setattr(rekey, "DECISION_WAIT_S", 0.5)
        ask = threading.Thread(
            target=lambda: answers.append(client.post(url.format(row), **sent)))
        with _long_run(client, path):  # the run holds the one place
            ask.start()
            ask.join(5)
            in_time = not ask.is_alive()
        ask.join()  # before the client closes

    assert in_time
    (answer,) = answers
    said = answer.json()["detail"] if answer.status_code == 409 else answer.text
    assert answer.status_code == (200 if url.startswith("/ui") else 409)
    assert "busy" in said
    assert row in canon.load_quarantine(path).entries


def test_the_places_are_made_in_the_event_loop(tmp_path):
    """anyio 4.0 and 4.1 cannot make a limiter outside of one."""
    path = _quarantined(tmp_path, 1)
    app = create_app(path)
    assert not app.state.writers

    with TestClient(app) as client:
        assert client.post(f"/quarantine/{_row(0)}/reject").status_code == 200
    assert app.state.writers


_NEW = "https://www.youtube.com/@z"


@pytest.mark.parametrize("url, body", [
    ("/collections", {"json": {"name": "z"}}),
    ("/ui/collections", {"data": {"name": "z"}}),
    ("/subscriptions", {"json": {"url": _NEW}}),
    ("/ui/subscriptions", {"data": {"url": _NEW}}),
])
def test_another_write_does_not_wait_behind_decisions(tmp_path, url, body):
    path = _quarantined(tmp_path, 1)
    with TestClient(create_app(path)) as client:
        waiting = [threading.Thread(target=client.post, args=(f"/quarantine/{_row(0)}/reject",))
                   for _ in range(9)]
        answers = []
        add = threading.Thread(
            target=lambda: answers.append(client.post(url, **body).status_code))
        with _long_run(client, path):
            for thread in waiting:
                thread.start()
            time.sleep(0.5)  # they hold or wait for every place of the decisions
            add.start()
            add.join(10)
            in_time = list(answers)
        for thread in [*waiting, add]:
            thread.join()

    assert in_time == [200]
