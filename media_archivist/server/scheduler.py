"""Tiny in-process task scheduler.

Persists task state to a sidecar ``<db>.tasks.json`` so a restart
re-queues anything that was still pending. Tasks run sequentially via
``asyncio.create_task``; this is good enough for a single-tenant local
service, with no external dependencies.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple, Union, get_args

from media_archivist._atomic import atomic_write_text
from media_archivist.models.api import (
    ArchiveRequest,
    DownloadRequest,
    EnrichRequest,
    SyncRequest,
    Task,
    TaskStatus,
)

TaskRequest = Union[ArchiveRequest, DownloadRequest, SyncRequest, EnrichRequest]

LOG = logging.getLogger("media_archivist.server.scheduler")

# Cap the pending-submission backlog so an abusive/looping caller can't grow
# memory (and the O(n) JSON rewrite on every TaskStore.save()) without
# bound. Past this many *queued* tasks, submit() raises asyncio.QueueFull,
# which routes.py/web.py translate into HTTP 429.
MAX_QUEUE_SIZE = 1000


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tasks_path(db_path: str) -> Path:
    return Path(db_path).with_suffix(".tasks.json")


class TaskStore:
    """JSON-backed map of task id → :class:`Task`."""

    def __init__(self, db_path: str) -> None:
        self.path = _tasks_path(db_path)
        self._backup = Path(f"{self.path}.bak")
        self.tasks: Dict[str, Task] = {}
        # add()/update() can be called concurrently from multiple
        # FastAPI threadpool worker threads (sync `def` handlers) as well
        # as from the event-loop thread running the scheduler's worker.
        # Without serializing save(), an older ledger can replace a newer one.
        self._lock = threading.Lock()
        self.load()

    def load(self) -> None:
        """Read the ledger, or its backup when the ledger is missing or broken."""
        tasks = self._read(self.path)
        self._good = tasks is not None  # only a good ledger may become the backup
        self._unkept = False  # a broken ledger whose bytes are nowhere else
        if tasks is None:
            tasks = self._read(self._backup)
            if tasks is None and self.path.exists():
                try:
                    self._keep_copy()
                except OSError:
                    self._unkept = True
                    LOG.exception("cannot keep a copy of %s: the task list stays in memory "
                                  "until there is one", self.path)
        self.tasks = tasks or {}

    @staticmethod
    def _read(path: Path) -> Optional[Dict[str, Task]]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return {tid: Task.model_validate(blob) for tid, blob in data.items()}
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            LOG.exception("cannot read %s", path)
            return None

    def _keep_copy(self) -> None:
        """Copy a broken ledger that has no backup, before a save writes over it."""
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return  # a person removed it
        copy, number = Path(f"{self.path}.broken"), 1
        while copy.exists():
            if copy.read_bytes() == data:
                return
            number += 1
            copy = Path(f"{self.path}.broken.{number}")
        atomic_write_text(str(copy), data)

    def save(self) -> None:
        # one save at a time, so that the backup is the ledger from before
        with self._lock:
            if self._unkept:
                try:
                    self._keep_copy()
                except OSError:
                    return  # logged at the load
                self._unkept = False
            payload = {tid: t.model_dump(mode="json") for tid, t in self.tasks.items()}
            text = json.dumps(payload, indent=2)
            if self._good and self.path.exists():
                try:
                    atomic_write_text(str(self._backup), self.path.read_bytes(), sync=False)
                except OSError:
                    LOG.exception("failed to back up %s", self.path)
            atomic_write_text(str(self.path), text)
            self._good = True

    def update_progress(self, task_id: str, progress: int) -> None:
        """Thread-safe, in-memory-only progress update.

        Called from arbitrary worker threads (e.g. a yt-dlp
        ``progress_hook`` running inside ``asyncio.to_thread``), so it
        must not race the other mutators of ``self.tasks``. It
        deliberately does *not* call :meth:`save` — a download can fire
        this many times a second, and persisting the full O(n) task
        ledger to disk on every tick would defeat the point of the
        lock-protected, atomic ``save()`` (needless disk I/O + lock
        contention). The final status transition (``ok``/``error``) is
        still persisted via :meth:`update`, same as today; a mid-flight
        crash just means the resumed progress% is stale, which is
        cosmetic — the task itself is correctly re-queued either way.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if task is not None:
                task.progress = max(0, min(100, progress))

    def add(self, request: TaskRequest) -> Task:
        task = Task(id=uuid.uuid4().hex, request=request)
        with self._lock:
            self.tasks[task.id] = task
        self.save()
        return task

    def update(self, task: Task) -> None:
        with self._lock:
            self.tasks[task.id] = task
        self.save()

    def get(self, task_id: str) -> Optional[Task]:
        return self.tasks.get(task_id)

    def counts(self) -> Dict[str, int]:
        """Number of tasks in each status."""
        with self._lock:
            statuses = [t.status for t in self.tasks.values()]
        return {s: statuses.count(s) for s in get_args(TaskStatus)}

    def page(self, *, status: Optional[str] = None, kind: Optional[str] = None,
             limit: int = 50, offset: int = 0) -> Tuple[int, List[Task]]:
        """``(matched, tasks)``: one page of tasks, newest first.

        Ordered by ``created``; tasks created in the same second keep their
        submission order, latest first.
        """
        with self._lock:
            tasks = list(self.tasks.values())
        tasks.reverse()
        tasks.sort(key=lambda t: t.created, reverse=True)
        if status is not None:
            tasks = [t for t in tasks if t.status == status]
        if kind is not None:
            tasks = [t for t in tasks if t.kind == kind]
        return len(tasks), tasks[offset:offset + limit]

    def pending(self) -> List[Task]:
        return [t for t in self.tasks.values() if t.status in {"queued", "running"}]


class Scheduler:
    """Sequential async runner over a :class:`TaskStore`."""

    def __init__(self, db_path: str,
                 worker: Callable[[Task], Awaitable[None]]) -> None:
        self.db_path = db_path
        self.store = TaskStore(db_path)
        self._worker = worker
        self._queue: asyncio.Queue[Task] = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._saving: Optional[asyncio.Task] = None
        # Re-queue anything still pending from a previous run.
        for t in self.store.pending():
            t.status = "queued"
            t.started = None
            try:
                self.store.update(t)
            except OSError:
                LOG.exception("cannot save the task list; the next change writes it")
            self._queue.put_nowait(t)

    def submit(self, request: TaskRequest) -> Task:
        # Bound the backlog: an unbounded queue lets a runaway/abusive
        # caller grow memory (and the O(n) JSON rewrite on every
        # TaskStore.save()) without limit. Check-then-enqueue is advisory
        # (a concurrent submit could slip in between the check and the
        # actual put), which is fine — the goal is a sane ceiling, not
        # exact admission control — and the underlying
        # ``self._queue.put_nowait`` still raises ``asyncio.QueueFull`` as
        # the hard backstop if it ever does race over the limit.
        if self._queue.full():
            raise asyncio.QueueFull(
                f"archive queue full ({MAX_QUEUE_SIZE} pending tasks)"
            )
        task = self.store.add(request)
        # ``submit`` may be called from a FastAPI sync (threadpool) handler,
        # i.e. from a thread other than the one running the event loop.
        # asyncio.Queue is not thread-safe: put_nowait() touches an
        # asyncio.Future owned by the loop, and calling it from a foreign
        # thread races with the loop and can raise or corrupt scheduler
        # state. Marshal the enqueue onto the loop thread when we know it;
        # the synchronous store.add() above still makes the task visible to
        # GET /tasks/{id} immediately regardless.
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, task)
        else:
            self._queue.put_nowait(task)
        return task

    async def _run(self) -> None:
        while True:
            task = await self._queue.get()
            task.status = "running"
            task.started = _utcnow()
            await self._save(task)
            try:
                await self._worker(task)
                task.status = "ok"
            except Exception as exc:
                LOG.exception("task %s failed", task.id)
                task.status = "error"
                task.error = repr(exc)
            task.finished = _utcnow()
            await self._save(task)

    async def _save(self, task: Task) -> None:
        # a stop must not cancel a save that waits for a free thread
        self._saving = asyncio.create_task(asyncio.to_thread(self.store.update, task))
        await asyncio.shield(self._saving)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._saving:
            try:
                await self._saving
            except OSError:
                LOG.exception("the last save of the task ledger failed")
