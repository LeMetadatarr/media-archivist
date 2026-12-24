# SPDX-License-Identifier: Apache-2.0
"""``enrich --content-type`` with the real classifier, read by canonicalize."""
from __future__ import annotations

import logging
import sys

import pytest
from mediavocab import MediaType

from media_archivist.canonicalize import signals_from_entry
from media_archivist.enrich import EnrichKind, available_enrichers, content_type, enrich
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.raw import Source
from media_archivist.storage import EnvelopeJsonStorage

URL = "https://www.youtube.com/watch?v=abc"


def row(title, **fields):
    return {"source": "youtube", "url": URL, "videoId": "abc", "title": title, **fields}


@pytest.mark.parametrize("raw, label", [
    (row("Breaking Bad S01E01"), "episodic_series"),
    (row("Daft Punk - One More Time (Official Music Video)"), "music_video"),
    (row("Naruto anime", duration=1440.0), "short_film"),
    (row("Jazz FM", is_live=True), "radio"),
    (row("BBC Breaking News Live", is_live=True), "tv"),
])
def test_the_label_is_the_media_type(raw, label):
    block = content_type.classify_youtube_row(raw)
    assert block.label == label
    assert block.confidence >= content_type.STATED_CONFIDENCE
    assert block.classifier == "mediavocab.text.classify_video"


@pytest.mark.parametrize("title", ["Ape", "Dune - Official Trailer"])
def test_a_row_with_no_known_medium_gets_no_label(title):
    assert content_type.classify_youtube_row(row(title)) is None


@pytest.mark.parametrize("raw, medium", [
    (row("Breaking Bad S01E01"), MediaType.EPISODIC_SERIES),
    (row("Naruto anime", duration=1440.0), MediaType.SHORT_FILM),
    (row("Jazz FM", is_live=True), MediaType.RADIO),
    (row("BBC Breaking News Live", is_live=True), MediaType.TV),
])
def test_canonicalize_reads_the_stored_label(tmp_path, raw, medium):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db[URL] = raw
    db.store()

    assert enrich(path, [EnrichKind.CONTENT_TYPE]) == (1, 1)
    stored = EnvelopeJsonStorage(path)[URL]
    entry = MediaEntry.build(source=Source.YOUTUBE, url=URL, title=raw["title"], raw=stored)
    assert signals_from_entry(entry).medium == medium


def test_the_medium_of_the_user_wins_over_the_classifier():
    stored = row("Jazz FM", _meta={"medium": "movie", "enriched": {"content_type": {
        "label": "radio", "classifier": "mediavocab.text.classify_video"}}})
    entry = MediaEntry.build(source=Source.YOUTUBE, url=URL, title="Jazz FM", raw=stored)
    assert signals_from_entry(entry).medium == MediaType.MOVIE


def test_a_missing_package_is_named_once(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "mediavocab.text", None)
    content_type._classifier.cache_clear()
    try:
        with caplog.at_level(logging.WARNING):
            assert content_type.classify_youtube_row(row("Jazz FM")) is None
            assert content_type.classify_youtube_row(row("Jazz FM")) is None
            assert EnrichKind.CONTENT_TYPE not in available_enrichers()
    finally:
        content_type._classifier.cache_clear()
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["mediavocab.text is not installed: content-type enrichment skipped"]


def test_content_type_is_available():
    assert EnrichKind.CONTENT_TYPE in available_enrichers()
