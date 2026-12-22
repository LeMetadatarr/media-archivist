"""Offline tests for AniListProvider, JikanAnimeProvider, JikanMangaProvider — all captured fixtures, no live HTTP calls."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mediavocab import MediaType
from metadatarr.resolve.entities import EntityRole
from mediavocab.models.signals import Signals
from media_archivist.providers import all_providers
from metadatarr.resolve.providers.anilist import AniListProvider
from metadatarr.resolve.providers.jikan import JikanAnimeProvider, JikanMangaProvider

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

def test_all_new_providers_registered():
    keys = set(all_providers())
    assert {"anilist", "jikan_anime", "jikan_manga"}.issubset(keys)


def test_all_new_providers_available():
    p = all_providers()
    for name in ("anilist", "jikan_anime", "jikan_manga"):
        assert p[name].is_available(), f"{name} should be available"


# ---------------------------------------------------------------------------
# AniList — Cowboy Bebop (anime)
# ---------------------------------------------------------------------------

@pytest.fixture()
def anilist_anime(monkeypatch):
    import metadatarr.resolve.providers.anilist as mod
    _fake_session(monkeypatch, mod, "anilist_cowboy_bebop.json")
    return AniListProvider()


def test_anilist_anime_returns_match(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m is not None
    assert m.provider == "anilist"
    assert m.signals.medium == MediaType.EPISODIC_SERIES


def test_anilist_anime_id(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m.external_ids.anilist_id == 1


def test_anilist_anime_title(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert "Cowboy Bebop" in m.signals.title


def test_anilist_anime_year(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m.signals.year == 1998


def test_anilist_anime_director_relation(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    directors = m.relations.get(EntityRole.DIRECTOR)
    assert directors, "expected director relation"
    names = [e.name for e in directors]
    assert any("Watanabe" in n for n in names)


def test_anilist_anime_studio_relation(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    studios = m.relations.get(EntityRole.STUDIO)
    assert studios
    assert studios[0].name == "Sunrise"
    assert studios[0].external_ids.anilist_studio_id == 14


def test_anilist_anime_confidence(anilist_anime):
    m = anilist_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m.confidence == 0.90


def test_anilist_skips_non_anime_manga():
    p = AniListProvider()
    assert p.lookup(Signals(title="X", medium=MediaType.MOVIE)) is None
    assert p.lookup(Signals(title="X", medium=MediaType.BOOK)) is None


def test_anilist_no_title_returns_none():
    assert AniListProvider().lookup(Signals()) is None


def test_anilist_network_error(monkeypatch):
    import metadatarr.resolve.providers.anilist as mod
    session = _fake_session(monkeypatch, mod, error=ConnectionError("timeout"))
    assert AniListProvider().lookup(Signals(title="X", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"])) is None
    assert session.post.called


def test_anilist_empty_response(monkeypatch):
    import metadatarr.resolve.providers.anilist as mod
    session = _fake_session(monkeypatch, mod, payload={"data": {"Media": None}})
    assert AniListProvider().lookup(Signals(title="ZZZNOTFOUND", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"])) is None
    assert session.post.called


# ---------------------------------------------------------------------------
# AniList — Berserk (manga)
# ---------------------------------------------------------------------------

@pytest.fixture()
def anilist_manga(monkeypatch):
    import metadatarr.resolve.providers.anilist as mod
    _fake_session(monkeypatch, mod, "anilist_berserk_manga.json")
    return AniListProvider()


def test_anilist_manga_returns_match(anilist_manga):
    m = anilist_manga.lookup(Signals(title="Berserk", medium=MediaType.COMIC, content_genres=["manga"]))
    assert m is not None
    assert m.signals.medium == MediaType.COMIC


def test_anilist_manga_id(anilist_manga):
    m = anilist_manga.lookup(Signals(title="Berserk", medium=MediaType.COMIC, content_genres=["manga"]))
    assert m.external_ids.anilist_id is not None


# ---------------------------------------------------------------------------
# Jikan — Cowboy Bebop (anime)
# ---------------------------------------------------------------------------

@pytest.fixture()
def jikan_anime(monkeypatch):
    import metadatarr.resolve.providers.jikan as mod
    _fake_session(monkeypatch, mod, "jikan_cowboy_bebop.json")
    return JikanAnimeProvider()


def test_jikan_anime_returns_match(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m is not None
    assert m.provider == "jikan_anime"
    assert m.signals.medium == MediaType.EPISODIC_SERIES


def test_jikan_anime_mal_id(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m.external_ids.mal_id == 1


def test_jikan_anime_year(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m.signals.year == 1998


def test_jikan_anime_title_english(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert "Cowboy Bebop" in m.signals.title


def test_jikan_anime_studio_relation(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    studios = m.relations.get(EntityRole.STUDIO)
    assert studios


def test_jikan_anime_japanese_title_in_extra(jikan_anime):
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert "title_japanese" in m.external_ids.extra


def test_jikan_anime_year_filter(jikan_anime):
    # Year 1998 matches fixture; 1999 is outside the ±1 window so no filter applies
    m = jikan_anime.lookup(Signals(title="Cowboy Bebop", year=1998, medium=MediaType.EPISODIC_SERIES, content_genres=["anime"]))
    assert m is not None


def test_jikan_anime_skips_manga():
    assert JikanAnimeProvider().lookup(Signals(title="X", medium=MediaType.COMIC, content_genres=["manga"])) is None


def test_jikan_anime_no_title_returns_none():
    assert JikanAnimeProvider().lookup(Signals()) is None


def test_jikan_anime_network_error(monkeypatch):
    import metadatarr.resolve.providers.jikan as mod
    session = _fake_session(monkeypatch, mod, error=ConnectionError("timeout"))
    assert JikanAnimeProvider().lookup(Signals(title="X", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"])) is None
    assert session.get.called


def test_jikan_anime_empty_response(monkeypatch):
    import metadatarr.resolve.providers.jikan as mod
    session = _fake_session(monkeypatch, mod, payload={"data": []})
    assert JikanAnimeProvider().lookup(Signals(title="ZZZNOTFOUND", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"])) is None
    assert session.get.called


# ---------------------------------------------------------------------------
# Jikan — Berserk (manga)
# ---------------------------------------------------------------------------

@pytest.fixture()
def jikan_manga(monkeypatch):
    import metadatarr.resolve.providers.jikan as mod
    _fake_session(monkeypatch, mod, "jikan_berserk_manga.json")
    return JikanMangaProvider()


def test_jikan_manga_returns_match(jikan_manga):
    m = jikan_manga.lookup(Signals(title="Berserk", medium=MediaType.COMIC, content_genres=["manga"]))
    assert m is not None
    assert m.provider == "jikan_manga"
    assert m.signals.medium == MediaType.COMIC


def test_jikan_manga_mal_id(jikan_manga):
    m = jikan_manga.lookup(Signals(title="Berserk", medium=MediaType.COMIC, content_genres=["manga"]))
    assert m.external_ids.mal_id is not None


def test_jikan_manga_author_relation(jikan_manga):
    m = jikan_manga.lookup(Signals(title="Berserk", medium=MediaType.COMIC, content_genres=["manga"]))
    authors = m.relations.get(EntityRole.AUTHOR)
    assert authors
    # Miura Kentarou — MAL stores "Miura, Kentarou", provider should flip it
    names = [e.name for e in authors]
    assert any("Miura" in n for n in names)


def test_jikan_manga_skips_anime():
    assert JikanMangaProvider().lookup(Signals(title="X", medium=MediaType.EPISODIC_SERIES, content_genres=["anime"])) is None


def test_jikan_manga_no_title_returns_none():
    assert JikanMangaProvider().lookup(Signals()) is None


