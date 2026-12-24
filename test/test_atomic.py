"""Atomic-write helper and the canonicalize write-ordering contract — offline.

Covers truncation safety of :mod:`media_archivist._atomic` and the
sidecars-first / envelope-last ordering enforced by ``canonicalize()``.
"""
from __future__ import annotations

import os
import stat
import tempfile
import threading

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

from media_archivist import _atomic
from media_archivist._atomic import atomic_write_json, atomic_write_text
from media_archivist.canonicalize import canonicalize
from media_archivist.dedupe import read_links_sidecar, write_dedupe_jsonl, write_links_sidecar
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.raw import Source
from media_archivist.storage import EnvelopeJsonStorage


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
# Destination: file mode, symlinks, pipes
# ---------------------------------------------------------------------------

@pytest.fixture
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_database_store_keeps_the_file_mode(tmp_path, umask_022):
    path = tmp_path / "db.json"
    db = EnvelopeJsonStorage(str(path))
    db.store()
    assert _mode(path) == 0o644  # a new file follows the umask
    path.chmod(0o664)
    db.store()
    assert _mode(path) == 0o664


def test_database_store_writes_through_a_symlink(tmp_path):
    real = tmp_path / "disk" / "db.json"
    real.parent.mkdir()
    real.write_text("{}")
    path = tmp_path / "db.json"
    path.symlink_to(real)
    db = EnvelopeJsonStorage(str(path))
    db["a"] = {"source": "bandcamp", "url": "a", "title": "Hello"}
    db.store()
    assert path.is_symlink()
    assert "Hello" in real.read_text()


# ---------------------------------------------------------------------------
# Links sidecar and dedupe JSONL
# ---------------------------------------------------------------------------

LINKS = {"b2": ["y", "z"], "a1": ["é", "x"]}
LINKS_BYTES = """{
  "a1": [
    "é",
    "x"
  ],
  "b2": [
    "y",
    "z"
  ]
}""".encode()


def _entries():
    return [MediaEntry.build(source=Source.BANDCAMP, url=url, title=title, raw={}, artist="Foo")
            for url, title in (("u1", "Canção"), ("u2", "Second"))]


def test_links_sidecar_bytes_are_stable(tmp_path):
    db_path = str(tmp_path / "db.json")
    sidecar = write_links_sidecar(db_path, LINKS)
    assert sidecar == tmp_path / "db.links.json"
    assert sidecar.read_bytes() == LINKS_BYTES
    write_links_sidecar(db_path, read_links_sidecar(db_path))
    assert sidecar.read_bytes() == LINKS_BYTES


def test_dedupe_jsonl_bytes_are_stable(tmp_path):
    path = tmp_path / "out.jsonl"
    expected = "".join(e.model_dump_json() + "\n" for e in _entries()).encode()
    assert "Canção".encode() in expected
    for _ in range(2):
        assert write_dedupe_jsonl(iter(_entries()), str(path)) == 2
        assert path.read_bytes() == expected
    assert write_dedupe_jsonl([], str(path)) == 0
    assert path.read_bytes() == b""


def test_failed_links_write_keeps_the_old_sidecar(tmp_path):
    db_path = str(tmp_path / "db.json")
    write_links_sidecar(db_path, LINKS)
    with pytest.raises(TypeError):
        write_links_sidecar(db_path, {"a1": ["x", object()]})
    assert (tmp_path / "db.links.json").read_bytes() == LINKS_BYTES
    assert os.listdir(tmp_path) == ["db.links.json"]


def test_failed_dedupe_write_keeps_the_old_jsonl(tmp_path):
    path = tmp_path / "out.jsonl"
    write_dedupe_jsonl(_entries(), str(path))
    before = path.read_bytes()

    def stops_after_one():
        yield _entries()[1]
        raise RuntimeError("stopped")

    with pytest.raises(RuntimeError):
        write_dedupe_jsonl(stops_after_one(), str(path))
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["out.jsonl"]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("name,write", [
    ("db.links.json", lambda d: write_links_sidecar(str(d / "db.json"), LINKS)),
    ("out.jsonl", lambda d: write_dedupe_jsonl(_entries(), str(d / "out.jsonl"))),
])
def test_a_stop_before_the_replace_keeps_the_old_file(tmp_path, monkeypatch, name, write, linked):
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / name).write_bytes(b"old")
    folder = disk
    if linked:
        folder = tmp_path / "links"
        folder.mkdir()
        (folder / name).symlink_to(disk / name)

    def stop(src, dst):
        assert os.path.dirname(src) == os.path.dirname(dst) == str(disk.resolve())
        assert (disk / name).read_bytes() == b"old"
        raise KeyboardInterrupt

    monkeypatch.setattr(_atomic.os, "replace", stop)
    with pytest.raises(KeyboardInterrupt):
        write(folder)
    assert (disk / name).read_bytes() == b"old"
    assert os.listdir(disk) == [name]


def test_dedupe_jsonl_keeps_the_file_mode(tmp_path, umask_022):
    path = tmp_path / "out.jsonl"
    write_dedupe_jsonl(_entries(), str(path))
    assert _mode(path) == 0o644
    for mode in (0o664, 0o600):
        path.chmod(mode)
        write_dedupe_jsonl(_entries(), str(path))
        assert _mode(path) == mode


def test_dedupe_jsonl_keeps_the_group(tmp_path):
    path = tmp_path / "out.jsonl"
    write_dedupe_jsonl(_entries(), str(path))
    gid = next((g for g in os.getgroups() if g != os.getegid()), os.getegid())
    os.chown(path, -1, gid)
    write_dedupe_jsonl(_entries(), str(path))
    assert path.stat().st_gid == gid


def test_dedupe_jsonl_can_go_to_a_pipe(tmp_path):
    """``dedupe --output /dev/stdout | jq`` writes to a file that no rename can replace."""
    r, w = os.pipe()
    with os.fdopen(r, "rb") as reader:
        try:
            assert write_dedupe_jsonl(_entries(), f"/dev/fd/{w}") == 2
        finally:
            os.close(w)
        assert reader.read().count(b"\n") == 2


def test_dedupe_jsonl_can_go_to_an_open_file_without_a_name():
    """A caller can capture stdout in a temporary file that has no path."""
    with tempfile.TemporaryFile() as f:
        assert write_dedupe_jsonl(_entries(), f"/dev/fd/{f.fileno()}") == 2
        f.seek(0)
        assert f.read().count(b"\n") == 2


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
