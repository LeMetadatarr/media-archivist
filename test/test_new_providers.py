"""Offline tests for LibriVoxProvider and ApplePodcastsProvider.

The provider's HTTP session is replaced by a fake that replays the
captured fixtures in test/fixtures/.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock

import pytest

from mediavocab import MediaType
from metadatarr.resolve.entities import EntityRole
from mediavocab.models.signals import Signals
from media_archivist.providers import all_providers
from metadatarr.resolve.providers.librivox import LibriVoxProvider
from metadatarr.resolve.providers.podcast_index import ApplePodcastsProvider

FIXTURES = Path(__file__).parent / "fixtures"


def _fake_session(monkeypatch, module, fixture=None, payload=None, error=None):
    """Replace the provider module's HTTP session, whatever library it uses."""
    session = MagicMock()
    if fixture is not None:
        payload = json.loads((FIXTURES / fixture).read_text(encoding="utf-8"))
    for call in (session.get, session.post):
        call.return_value.json.return_value = payload
        call.side_effect = error
    monkeypatch.setattr(module, "_SESSION", session)
    return session


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def test_librivox_registered():
    assert "librivox" in all_providers()


def test_apple_podcasts_registered():
    assert "apple_podcasts" in all_providers()


def test_librivox_always_available():
    assert LibriVoxProvider().is_available() is True


def test_apple_podcasts_always_available():
    assert ApplePodcastsProvider().is_available() is True


# ---------------------------------------------------------------------------
# LibriVox — Dracula fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def librivox_fixture(monkeypatch):
    import metadatarr.resolve.providers.librivox as mod
    _fake_session(monkeypatch, mod, "librivox_dracula.json")
    return LibriVoxProvider()


def test_librivox_returns_match(librivox_fixture):
    m = librivox_fixture.lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK))
    assert m is not None
    assert m.provider == "librivox"
    assert m.signals.medium == MediaType.AUDIOBOOK
    assert m.signals.title == "Dracula"


def test_librivox_external_id(librivox_fixture):
    m = librivox_fixture.lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK))
    assert m.external_ids.librivox_id == 271


def test_librivox_year_from_copyright(librivox_fixture):
    m = librivox_fixture.lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK))
    assert m.signals.year == 1897


def test_librivox_language(librivox_fixture):
    m = librivox_fixture.lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK))
    assert m.signals.language == "English"


def test_librivox_author_relation(librivox_fixture):
    m = librivox_fixture.lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK))
    authors = m.relations.get(EntityRole.AUTHOR)
    assert authors and len(authors) == 1
    assert authors[0].name == "Bram Stoker"
    assert authors[0].external_ids.extra.get("librivox_author_id") == "138"


def test_librivox_skips_non_audiobook():
    p = LibriVoxProvider()
    assert p.lookup(Signals(title="Dracula", medium=MediaType.MOVIE)) is None


def test_librivox_no_title_returns_none():
    assert LibriVoxProvider().lookup(Signals()) is None


def test_librivox_empty_response(monkeypatch):
    import metadatarr.resolve.providers.librivox as mod
    session = _fake_session(monkeypatch, mod, payload={"books": []})
    assert LibriVoxProvider().lookup(Signals(title="ZZZNOTFOUND", medium=MediaType.AUDIOBOOK)) is None
    assert session.get.called


def test_librivox_network_error_returns_none(monkeypatch):
    import metadatarr.resolve.providers.librivox as mod
    session = _fake_session(monkeypatch, mod, error=ConnectionError("timeout"))
    assert LibriVoxProvider().lookup(Signals(title="Dracula", medium=MediaType.AUDIOBOOK)) is None
    assert session.get.called


# ---------------------------------------------------------------------------
# ApplePodcastsProvider — Serial fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def apple_fixture(monkeypatch):
    import metadatarr.resolve.providers.podcast_index as mod
    _fake_session(monkeypatch, mod, "apple_podcasts_serial.json")
    return ApplePodcastsProvider()


def test_apple_podcasts_returns_match(apple_fixture):
    m = apple_fixture.lookup(Signals(title="Serial", medium=MediaType.PODCAST))
    assert m is not None
    assert m.provider == "apple_podcasts"
    assert m.signals.medium == MediaType.PODCAST
    assert "Serial" in m.signals.title


def test_apple_podcasts_external_id(apple_fixture):
    m = apple_fixture.lookup(Signals(title="Serial", medium=MediaType.PODCAST))
    assert m.external_ids.apple_podcast_id == 917918570


def test_apple_podcasts_host_relation(apple_fixture):
    m = apple_fixture.lookup(Signals(title="Serial", medium=MediaType.PODCAST))
    hosts = m.relations.get(EntityRole.HOST)
    assert hosts and hosts[0].name == "Serial Productions & The New York Times"


def test_apple_podcasts_audiodrama_uses_voice_actor(apple_fixture):
    m = apple_fixture.lookup(Signals(title="Serial", medium=MediaType.AUDIO_DRAMA))
    assert m is not None
    assert m.signals.medium == MediaType.AUDIO_DRAMA
    voice_actors = m.relations.get(EntityRole.VOICE_ACTOR)
    assert voice_actors and voice_actors[0].name == "Serial Productions & The New York Times"


def test_apple_podcasts_skips_wrong_medium():
    p = ApplePodcastsProvider()
    assert p.lookup(Signals(title="X", medium=MediaType.MOVIE)) is None
    assert p.lookup(Signals(title="X", medium=MediaType.BOOK)) is None
    assert p.lookup(Signals(title="X", medium=MediaType.MUSIC)) is None


def test_apple_podcasts_no_title_returns_none():
    assert ApplePodcastsProvider().lookup(Signals()) is None


def test_apple_podcasts_empty_response(monkeypatch):
    import metadatarr.resolve.providers.podcast_index as mod
    session = _fake_session(monkeypatch, mod, payload={"results": []})
    assert ApplePodcastsProvider().lookup(Signals(title="ZZZNOTFOUND", medium=MediaType.PODCAST)) is None
    assert session.get.called


def test_apple_podcasts_network_error_returns_none(monkeypatch):
    import metadatarr.resolve.providers.podcast_index as mod
    session = _fake_session(monkeypatch, mod, error=ConnectionError("timeout"))
    assert ApplePodcastsProvider().lookup(Signals(title="Serial", medium=MediaType.PODCAST)) is None
    assert session.get.called


def test_apple_podcasts_confidence(apple_fixture):
    m = apple_fixture.lookup(Signals(title="Serial", medium=MediaType.PODCAST))
    assert m.confidence == 0.75
