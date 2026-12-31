# SPDX-License-Identifier: Apache-2.0
"""``enrich --content-type`` with the real classifier, read by canonicalize."""
from __future__ import annotations

import logging
import sys

import pytest
from mediavocab import MediaType

from media_archivist.canonicalize import signals_from_entry
from media_archivist.enrich import EnrichKind, available_enrichers, content_type, enrich, orchestrator
from media_archivist.models.canonical import MediaEntry
from media_archivist.models.enriched import TranscriptBlock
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


@pytest.mark.parametrize("title", ["Ape", "Some video"])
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


def stored_medium(path, title, source=Source.YOUTUBE):
    stored = EnvelopeJsonStorage(path)[URL]
    entry = MediaEntry.build(source=source, url=URL, title=title, raw=stored)
    return signals_from_entry(entry).medium


def database(tmp_path, raw):
    path = str(tmp_path / "db.json")
    db = EnvelopeJsonStorage(path)
    db[URL] = raw
    db.store()
    return path


def labelled(title, label, **classifier):
    return row(title, _meta={"enriched": {"content_type": {"label": label, **classifier}}})


def test_a_label_written_by_hand_stays_one_when_another_enricher_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "fetch_youtube_transcript",
                        lambda url, languages: TranscriptBlock(language="en"))
    path = database(tmp_path, labelled("Some video", "tv"))

    assert enrich(path, [EnrichKind.TRANSCRIPTS]) == (1, 1)
    assert "classifier" not in EnvelopeJsonStorage(path)[URL]["_meta"]["enriched"]["content_type"]
    assert stored_medium(path, "Some video") == MediaType.EPISODIC_SERIES


def test_a_youtube_music_row_stays_music(tmp_path):
    title = "Donovan - Season of the Witch"
    path = database(tmp_path, {**row(title), "source": "youtube_music"})

    assert enrich(path, [EnrichKind.CONTENT_TYPE]) == (1, 1)
    assert stored_medium(path, title, Source.YOUTUBE_MUSIC) == MediaType.MUSIC


@pytest.mark.parametrize("classifier", [
    "mediavocab.text.classify_video", "tutubo.content_type.classify_video",
])
def test_overwrite_removes_an_old_label_with_no_answer(tmp_path, classifier):
    path = database(tmp_path, labelled("Some video", "episodic_series", classifier=classifier))

    assert enrich(path, [EnrichKind.CONTENT_TYPE], overwrite=True) == (1, 1)
    assert "content_type" not in EnvelopeJsonStorage(path)[URL]["_meta"]["enriched"]


def test_overwrite_keeps_a_label_written_by_hand(tmp_path):
    path = database(tmp_path, labelled("Some video", "tv"))

    assert enrich(path, [EnrichKind.CONTENT_TYPE], overwrite=True) == (1, 0)
    assert stored_medium(path, "Some video") == MediaType.EPISODIC_SERIES


@pytest.mark.parametrize("title", ["Dune - Official Trailer", "Severance Season 2 Trailer"])
def test_a_trailer_keeps_its_form(tmp_path, title):
    path = database(tmp_path, row(title))

    assert enrich(path, [EnrichKind.CONTENT_TYPE]) == (1, 1)
    assert EnvelopeJsonStorage(path)[URL]["_meta"]["enriched"]["content_type"]["label"] == "trailer"
    assert stored_medium(path, title) == MediaType.GENERIC


def stored_block(path):
    return EnvelopeJsonStorage(path)[URL]["_meta"]["enriched"]["content_type"]


TUTUBO = "tutubo.content_type.classify_video"


@pytest.mark.parametrize("title", [
    "Breaking Bad S01E01 fan cut", "Dune - Official Trailer",
    "Daft Punk - One More Time (Official Music Video)",
])
@pytest.mark.parametrize("block", [
    {"label": "movie"},
    {"label": "movie", "note": "mine"},  # a key that the model does not know
    *[{"label": label, "classifier": TUTUBO} for label in
      ("tv", "tv_show", "series", "film", "music", "book", "manga", "game", "Series",
       "audio_drama", "audiodrama", "audio_book", "video_game")],
], ids=lambda b: "-".join(str(v).split(".")[0] for v in b.values()))
@pytest.mark.parametrize("overwrite", [True, False], ids=["overwrite", "plain"])
def test_a_label_of_a_person_is_not_classified(tmp_path, title, block, overwrite):
    path = database(tmp_path, row(title, _meta={"enriched": {"content_type": dict(block)}}))

    assert enrich(path, [EnrichKind.CONTENT_TYPE], overwrite=overwrite) == (1, 0)
    assert stored_block(path) == block


@pytest.mark.parametrize("label", ["movie", "anime", "audiobook", "podcast", "music_video"])
def test_overwrite_replaces_a_label_that_tutubo_could_write(tmp_path, label):
    path = database(tmp_path, labelled("Breaking Bad S01E01", label, classifier=TUTUBO))

    assert enrich(path, [EnrichKind.CONTENT_TYPE], overwrite=True) == (1, 1)
    assert stored_block(path)["label"] == "episodic_series"
