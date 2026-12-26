"""The task list survives a broken file, a full disk and a kill."""
from __future__ import annotations

import asyncio
import errno
import os

import pytest

from media_archivist.models.api import ArchiveRequest
from media_archivist.server import scheduler as scheduler_module
from media_archivist.server.scheduler import Scheduler, TaskStore

BROKEN = {"cut": b'{"half', "empty": b"", "a list": b"[]", "a number as a task": b'{"a": 1}',
          "another encoding": b"\xff\xfe{}"}


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "db.json")


def _two_tasks(db):
    store = TaskStore(db)
    store.add(ArchiveRequest(url="https://example.com/a"))
    store.add(ArchiveRequest(url="https://example.com/b"))
    store.save()  # the backup holds both
    return store.path, store.path.with_name(store.path.name + ".bak")


def _break(path, content):
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)


def _start(db):
    async def worker(task):
        pass

    return Scheduler(db, worker).store


def _full_disk(*args, **kwargs):
    raise OSError(errno.ENOSPC, "no space")


LOST = pytest.mark.parametrize("content", [None, *BROKEN.values()], ids=["missing", *BROKEN])


@LOST
def test_the_backup_is_taken_and_stays(db, content):
    path, backup = _two_tasks(db)
    good = backup.read_bytes()
    _break(path, content)
    store = TaskStore(db)
    assert len(store.tasks) == 2
    store.save()
    assert backup.read_bytes() == good  # a broken file is never its new content
    assert len(TaskStore(db).tasks) == 2
    assert not list(path.parent.glob("*.broken*"))  # the backup is the copy


@LOST
def test_a_full_disk_does_not_stop_the_start(db, monkeypatch, content):
    path, backup = _two_tasks(db)
    good = backup.read_bytes()
    _break(path, content)
    monkeypatch.setattr(scheduler_module, "atomic_write_text", _full_disk)
    for _ in range(2):
        assert len(_start(db).tasks) == 2
    assert backup.read_bytes() == good


def test_a_read_only_folder_does_not_stop_the_start(db, tmp_path):
    path, backup = _two_tasks(db)
    good = backup.read_bytes()
    _break(path, BROKEN["cut"])
    tmp_path.chmod(0o500)
    try:
        if os.access(tmp_path, os.W_OK):
            pytest.skip("this user writes into a read-only folder")
        assert len(_start(db).tasks) == 2
    finally:
        tmp_path.chmod(0o700)
    assert backup.read_bytes() == good and path.read_bytes() == BROKEN["cut"]


@pytest.mark.parametrize("step", [1, 2])
@LOST
def test_a_kill_between_the_steps_keeps_the_tasks(db, monkeypatch, content, step):
    path, _ = _two_tasks(db)
    _break(path, content)
    real, calls = scheduler_module.atomic_write_text, []

    def killed(*args, **kwargs):
        calls.append(args)
        if len(calls) == step:
            raise KeyboardInterrupt
        real(*args, **kwargs)

    monkeypatch.setattr(scheduler_module, "atomic_write_text", killed)
    store = TaskStore(db)
    for _ in range(2):
        try:
            store.save()
        except KeyboardInterrupt:
            break
    monkeypatch.undo()
    assert len(TaskStore(db).tasks) == 2


@pytest.mark.parametrize("full", [False, True], ids=["room", "full disk"])
def test_two_broken_files_give_an_empty_list_and_a_copy(db, monkeypatch, full):
    path, backup = _two_tasks(db)
    path.write_bytes(b'{"half')
    backup.write_bytes(b'{"other')
    if full:
        monkeypatch.setattr(scheduler_module, "atomic_write_text", _full_disk)
    for _ in range(2):
        assert _start(db).tasks == {}
    if full:
        assert path.read_bytes() == b'{"half'  # no copy, so nothing is written
    else:
        kept = lambda: sorted(p.read_bytes() for p in path.parent.glob("*.broken*"))
        assert kept() == [b'{"half', b'{"other']  # not one for each start
        TaskStore(db).save()
        assert backup.read_bytes() == b'{"other' and kept() == [b'{"half', b'{"other']
        path.write_bytes(b'{"again')
        backup.write_bytes(b"")  # an empty file gets no copy
        TaskStore(db)
        assert kept() == [b'{"again', b'{"half', b'{"other']


def test_a_broken_file_with_no_copy_is_not_written_over(db, monkeypatch, caplog):
    path, backup = _two_tasks(db)
    path.write_bytes(b'{"half')
    backup.write_bytes(b"")
    real = scheduler_module.atomic_write_text

    def no_copy(target, *args, **kwargs):
        if ".broken" in target:
            _full_disk()
        real(target, *args, **kwargs)

    monkeypatch.setattr(scheduler_module, "atomic_write_text", no_copy)
    store = TaskStore(db)
    task = store.add(ArchiveRequest(url="https://example.com/c"))
    store.save()
    assert path.read_bytes() == b'{"half' and list(store.tasks) == [task.id]
    assert sum("cannot keep a copy" in r.message for r in caplog.records) == 1
    monkeypatch.undo()
    store.save()
    assert path.with_name(path.name + ".broken").read_bytes() == b'{"half'
    assert list(TaskStore(db).tasks) == [task.id]


def test_a_ledger_damaged_while_the_server_runs_is_not_the_backup(db, monkeypatch):
    path, _ = _two_tasks(db)
    store = TaskStore(db)
    path.write_bytes(b'{"half')
    real = scheduler_module.atomic_write_text

    def killed(target, *args, **kwargs):
        if target == str(path):
            raise KeyboardInterrupt  # between the backup and the ledger
        real(target, *args, **kwargs)

    monkeypatch.setattr(scheduler_module, "atomic_write_text", killed)
    with pytest.raises(KeyboardInterrupt):
        store.save()
    monkeypatch.undo()
    assert len(TaskStore(db).tasks) == 2


@pytest.mark.parametrize("ledger", [None, b'{"half'], ids=["missing", "broken"])
def test_a_broken_backup_is_copied_before_it_is_replaced(db, ledger):
    path, backup = _two_tasks(db)
    _break(path, ledger)
    backup.write_bytes(b'{"other')
    store = TaskStore(db)
    store.save()
    store.save()
    kept = {p.name: p.read_bytes() for p in path.parent.glob("*.broken*")}
    assert kept[backup.name + ".broken"] == b'{"other'
    assert kept.get(path.name + ".broken") == ledger
