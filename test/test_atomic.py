"""Atomic-write helper and the canonicalize write-ordering contract — offline.

Covers truncation safety of :mod:`media_archivist._atomic` and the
sidecars-first / envelope-last ordering enforced by ``canonicalize()``.
"""
from __future__ import annotations

import asyncio
import errno
import os
import shutil
import stat
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from mediavocab import MediaType
from mediavocab.models import ExternalIds
from mediavocab.models.signals import Signals
from metadatarr.resolve.base import (
    MetadataProvider,
    ProviderMatch,
    _REGISTRY,
    register,
)

from media_archivist import _atomic, strm
from media_archivist._atomic import atomic_write_json, atomic_write_text
from media_archivist.canonicalize import canonicalize
from media_archivist.collections import CollectionSidecar, save_collections
from media_archivist.dedupe import write_dedupe_jsonl, write_links_sidecar
from media_archivist.models.api import ArchiveRequest
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.raw import Source
from media_archivist.server.scheduler import Scheduler, TaskStore
from media_archivist.storage import EnvelopeJsonStorage
from media_archivist.subscriptions import SubscriptionSidecar, save_subscriptions


# ---------------------------------------------------------------------------
# _atomic helper
# ---------------------------------------------------------------------------

def test_atomic_write_replaces_only_on_success(tmp_path):
    p = tmp_path / "data.json"
    atomic_write_json(str(p), {"a": 1})
    assert p.read_text() == '{\n    "a": 1\n}'
    # A second write replaces atomically and leaves no temp litter.
    atomic_write_json(str(p), {"a": 2, "b": [1, 2, 3]})
    assert p.read_text() == '{\n    "a": 2,\n    "b": [\n        1,\n        2,\n        3\n    ]\n}'
    assert [f.name for f in tmp_path.iterdir()] == ["data.json"]


def test_serialization_error_leaves_original_intact(tmp_path):
    p = tmp_path / "data.json"
    original = '{\n    "keep": "me"\n}'
    p.write_text(original)

    with pytest.raises(TypeError):
        atomic_write_json(str(p), {"bad": object()})

    # Original bytes untouched and no temp file left behind.
    assert p.read_text() == original
    assert [f.name for f in tmp_path.iterdir()] == ["data.json"]


def test_crash_between_temp_and_replace_leaves_original(tmp_path, monkeypatch):
    p = tmp_path / "data.json"
    original = "original-contents"
    p.write_text(original)

    def boom(src, dst):
        raise OSError("simulated crash during replace")

    monkeypatch.setattr(_atomic.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_text(str(p), "new-contents")

    assert p.read_text() == original
    # The temp file must be cleaned up even though replace failed.
    assert [f.name for f in tmp_path.iterdir()] == ["data.json"]


def test_concurrent_writes_never_collide_on_temp_name(tmp_path):
    """Two threads hammering the same path must never see a torn temp file.

    Reproduces the review's race: a temp name shared across concurrent
    writers to the same path (e.g. one keyed only by pid) lets one thread's
    ``os.replace``/cleanup race another's open temp file, raising
    ``FileNotFoundError``. With a unique-per-call temp file (mkstemp) this
    never happens, and the file always holds one payload's full contents.
    """
    p = tmp_path / "shared.txt"
    payload_a = "A" * 37
    payload_b = "B" * 41
    errors = []

    def hammer(payload, n):
        for _ in range(n):
            try:
                atomic_write_text(str(p), payload)
            except Exception as exc:  # noqa: BLE001 - collecting for the assertion below
                errors.append(exc)

    t1 = threading.Thread(target=hammer, args=(payload_a, 300))
    t2 = threading.Thread(target=hammer, args=(payload_b, 300))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert errors == []
    assert p.read_text() in (payload_a, payload_b)


# ---------------------------------------------------------------------------
# canonicalize() ordering contract
# ---------------------------------------------------------------------------

class _StubProvider(MetadataProvider):
    name = "stub"
    media = {MediaType.MUSIC}

    def __init__(self, response=None, available=True):
        self.response = response
        self._available = available

    def is_available(self):
        return self._available

    def lookup(self, signals):
        return self.response


@pytest.fixture
def stub_registered():
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    yield
    _REGISTRY.clear()
    _REGISTRY.update(saved)


def _seed_db(tmp_path):
    db_path = tmp_path / "db.json"
    db = EnvelopeJsonStorage(str(db_path))
    db["a"] = {"source": "bandcamp", "url": "a", "title": "Hello",
               "artist": "Foo", "duration": 240}
    db.store()
    register(_StubProvider(ProviderMatch(
        provider="stub", confidence=0.95,
        signals=Signals(title="Hello", artist="Foo", year=1999, runtime=240,
                        medium=MediaType.MUSIC),
        external_ids=ExternalIds(musicbrainz_recording="mb-1"),
    )))
    return db_path


def test_canonicalize_single_store_at_end(tmp_path, stub_registered, monkeypatch):
    db_path = _seed_db(tmp_path)

    calls = {"n": 0}
    real_store = EnvelopeJsonStorage.store

    def counting_store(self, path=None):
        calls["n"] += 1
        return real_store(self, path)

    monkeypatch.setattr(EnvelopeJsonStorage, "store", counting_store)
    canonicalize(str(db_path), providers=["stub"])
    assert calls["n"] == 1


def test_write_order_sidecars_before_envelope(tmp_path, stub_registered, monkeypatch):
    db_path = _seed_db(tmp_path)

    order = []
    import media_archivist.canonicalize as cz

    def rec(name, fn):
        def wrapped(*args, **kwargs):
            order.append(name)
            return fn(*args, **kwargs)
        return wrapped

    monkeypatch.setattr(cz, "save_entities", rec("entities", cz.save_entities))
    monkeypatch.setattr(cz, "save_canonical", rec("canonical", cz.save_canonical))
    monkeypatch.setattr(cz, "save_quarantine", rec("quarantine", cz.save_quarantine))
    real_store = EnvelopeJsonStorage.store

    def store_recording(self, path=None):
        order.append("envelope")
        return real_store(self, path)

    monkeypatch.setattr(EnvelopeJsonStorage, "store", store_recording)

    canonicalize(str(db_path), providers=["stub"])

    assert order == ["entities", "canonical", "quarantine", "envelope"]


# ---------------------------------------------------------------------------
# what a write keeps: the old file, its mode and its link
# ---------------------------------------------------------------------------

def test_failed_links_write_keeps_the_old_sidecar(tmp_path):
    db_path = str(tmp_path / "db.json")
    sidecar = write_links_sidecar(db_path, {"a1": ["x", "y"]})
    before = sidecar.read_bytes()
    with pytest.raises(TypeError):
        write_links_sidecar(db_path, {"a1": ["x", object()]})
    assert sidecar.read_bytes() == before


def test_failed_dedupe_write_keeps_the_old_jsonl(tmp_path):
    path = tmp_path / "out.jsonl"
    entry = MediaEntry.build(source=Source.BANDCAMP, url="u1", title="T", raw={}, artist="Foo")
    assert write_dedupe_jsonl([entry, entry], str(path)) == 2
    before = path.read_bytes()

    def stops_after_one():
        yield entry
        raise RuntimeError("stopped")

    with pytest.raises(RuntimeError):
        write_dedupe_jsonl(stops_after_one(), str(path))
    assert path.read_bytes() == before


def _database(path):
    db = EnvelopeJsonStorage(str(path))
    db.store()
    return path


def _subscriptions(path):
    return save_subscriptions(str(path), SubscriptionSidecar())


def _collections(path):
    return save_collections(str(path), CollectionSidecar())


def _links(path):
    return write_links_sidecar(str(path), {"a": ["b"]})


def _tasks(path):
    store = TaskStore(str(path))
    store.add(ArchiveRequest(url="https://example.com/a"))
    return store.path


WRITERS = [_database, _subscriptions, _collections, _links, _tasks]


@pytest.mark.parametrize("write", WRITERS)
def test_a_write_keeps_the_mode_of_the_file(tmp_path, write):
    path = write(tmp_path / "db.json")
    for mode in (0o664, 0o600):
        path.chmod(mode)
        write(tmp_path / "db.json")
        assert stat.S_IMODE(os.stat(path).st_mode) == mode


@pytest.mark.parametrize("write", [w for w in WRITERS if w is not _subscriptions])
def test_a_new_file_follows_the_umask(tmp_path, write):
    old = os.umask(0o027)
    try:
        path = write(tmp_path / "db.json")
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640


@pytest.mark.parametrize("write", WRITERS)
def test_a_write_goes_through_a_symlink(tmp_path, write):
    link = write(tmp_path / "db.json")
    real = tmp_path / "disk" / link.name
    real.parent.mkdir()
    link.rename(real)
    real.write_text("{}")
    link.symlink_to(real)
    write(tmp_path / "db.json")
    assert link.is_symlink()
    assert real.read_text() != "{}"


def test_a_pipe_takes_the_text_itself(tmp_path):
    pipe = tmp_path / "out"
    os.mkfifo(pipe)
    read = []
    reader = threading.Thread(target=lambda: read.append(pipe.read_text()), daemon=True)
    reader.start()
    atomic_write_text(str(pipe), "line")
    reader.join(5)
    assert read == ["line"] and stat.S_ISFIFO(os.stat(pipe).st_mode)


def test_bytes_and_a_link_that_is_not_followed(tmp_path):
    real = tmp_path / "real"
    real.write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(real)
    atomic_write_text(str(link), b"\x00\n", follow_links=False)
    assert real.read_text() == "keep"
    assert not link.is_symlink() and link.read_bytes() == b"\x00\n"


def test_a_new_subscriptions_file_is_private(tmp_path):
    old = os.umask(0o022)  # a feed address can hold a secret
    try:
        path = _subscriptions(tmp_path / "db.json")
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


LONG_NAME = "x" * 250 + ".strm"  # 255 bytes, the most a name can have


def test_a_name_of_255_bytes_is_written(tmp_path):
    for text in ("first", "second"):
        atomic_write_text(str(tmp_path / LONG_NAME), text)
    assert [p.name for p in tmp_path.iterdir()] == [LONG_NAME]


def test_the_library_export_writes_a_name_of_255_bytes(tmp_path):
    strm._write(tmp_path / LONG_NAME, "text", strm.Written())
    assert (tmp_path / LONG_NAME).read_text() == "text"


def test_an_export_of_long_titles_writes_them_all_and_flushes_nothing(tmp_path, monkeypatch):
    db = EnvelopeJsonStorage(str(tmp_path / "db.json"))
    for n in range(3):
        db[f"u{n}"] = {"source": "bandcamp", "url": f"u{n}", "title": "\u044f" * 120 + str(n),
                       "artist": "a"}
    db.store()
    flushed = []
    monkeypatch.setattr(os, "fsync", flushed.append)
    assert strm.export_strm(str(tmp_path / "db.json"), str(tmp_path / "out"), nfo=True) == 3
    assert len(list((tmp_path / "out").rglob("*.strm"))) == 3
    assert not flushed


def test_a_read_only_file_is_replaced_and_stays_read_only(tmp_path):
    path = tmp_path / "file"
    path.write_text("old")
    os.utime(path, (0, 0))
    path.chmod(0o444)
    atomic_write_text(str(path), "")
    assert path.read_text() == "" and stat.S_IMODE(path.stat().st_mode) == 0o444
    assert path.stat().st_mtime > 0


def test_a_disk_that_refuses_modes_takes_the_write(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_text("old")

    def refuse(*args, **kwargs):
        raise PermissionError("this disk has no modes")

    path.chmod(0o600)  # such a disk gives every file one mode
    monkeypatch.setattr(os, "chmod", refuse)
    atomic_write_text(str(path), "new")
    assert path.read_text() == "new"


def test_a_write_keeps_extended_attributes(tmp_path):
    path = tmp_path / "file"
    path.write_text("old")
    try:
        os.setxattr(path, "user.note", b"kept")
    except OSError as error:
        pytest.skip(f"this disk takes no extended attributes: {error}")
    atomic_write_text(str(path), "new")
    assert os.getxattr(path, "user.note") == b"kept"


def test_a_write_keeps_the_access_list(tmp_path):
    if not shutil.which("setfacl"):
        pytest.skip("setfacl is not installed")
    path = tmp_path / "file"
    path.write_text("old")
    path.chmod(0o600)
    added = subprocess.run(["setfacl", "-m", "u:65534:rw", str(path)], capture_output=True)
    if added.returncode:
        pytest.skip(f"this disk takes no access lists: {added.stderr!r}")

    def acl():
        return subprocess.run(["getfacl", "-cn", str(path)], capture_output=True, text=True).stdout

    before = acl()
    atomic_write_text(str(path), "new")
    assert acl() == before and "group::---" in before


def test_the_ledger_flushes_itself_and_not_its_backup(tmp_path, monkeypatch):
    store = TaskStore(str(tmp_path / "db.json"))
    store.add(ArchiveRequest(url="https://example.com/a"))
    flushed = []
    monkeypatch.setattr(os, "fsync", flushed.append)
    store.add(ArchiveRequest(url="https://example.com/b"))
    assert len(flushed) == 2  # the ledger and its folder


def test_the_runner_saves_the_ledger_off_the_event_loop(tmp_path):
    threads = []

    async def worker(task):
        pass

    async def run():
        scheduler = Scheduler(str(tmp_path / "db.json"), worker)
        task = scheduler.submit(ArchiveRequest(url="https://example.com/a"))
        save = scheduler.store.save
        scheduler.store.save = lambda: (threads.append(threading.current_thread()), save())
        scheduler.start(asyncio.get_running_loop())
        while task.status != "ok" or len(threads) < 2:
            await asyncio.sleep(0.01)
        await scheduler.stop()
        return threading.current_thread()

    loop_thread = asyncio.run(asyncio.wait_for(run(), 10))
    assert len(threads) == 2 and loop_thread not in threads


def test_a_disk_that_cannot_flush_a_folder_takes_the_write(tmp_path, monkeypatch):
    real = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "cannot flush a folder")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    atomic_write_text(str(tmp_path / "file"), "new")
    assert (tmp_path / "file").read_text() == "new"


def test_the_library_export_flushes_its_files(tmp_path, monkeypatch):
    flushed = []
    monkeypatch.setattr(os, "fsync", flushed.append)
    strm._write(tmp_path / "movie.nfo", "text", strm.Written())
    assert len(flushed) == 2  # the file and its folder


@pytest.mark.parametrize("busy", ["every thread", "the save"])
def test_a_stop_keeps_the_last_save(tmp_path, busy):
    db, release = str(tmp_path / "db.json"), threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        finished = asyncio.Event()

        async def worker(task):
            if busy == "every thread":
                loop.run_in_executor(None, release.wait, 5)
            else:
                save = scheduler.store.save
                scheduler.store.save = lambda: (release.wait(5), save())
            finished.set()

        scheduler = Scheduler(db, worker)
        scheduler.submit(ArchiveRequest(url="https://example.com/a"))
        scheduler.start(loop)
        await finished.wait()
        await asyncio.sleep(0.05)
        stopping = asyncio.create_task(scheduler.stop())
        await asyncio.sleep(0.05)
        assert not stopping.done()
        release.set()
        await stopping
        assert TaskStore(db).pending() == []  # a new scheduler queues nothing

    asyncio.run(asyncio.wait_for(run(), 10))


def test_a_stop_after_a_failed_save_logs_it(tmp_path, caplog):
    async def worker(task):
        pass

    def fail():
        raise OSError("no room")

    async def run():
        scheduler = Scheduler(str(tmp_path / "db.json"), worker)
        scheduler.submit(ArchiveRequest(url="https://example.com/a"))
        scheduler.store.save = fail
        scheduler.start(asyncio.get_running_loop())
        while scheduler._saving is None or not scheduler._saving.done():
            await asyncio.sleep(0.01)
        await scheduler.stop()
        await scheduler.stop()

    asyncio.run(asyncio.wait_for(run(), 10))
    assert [r.message for r in caplog.records].count("the last save of the task ledger failed") == 2
