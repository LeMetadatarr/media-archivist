"""Content-type enrichment with ``mediavocab.text.classify_video``."""
from __future__ import annotations

import logging
from functools import lru_cache
from typing import Optional

from media_archivist.models.enriched import ContentTypeBlock

LOG = logging.getLogger("media_archivist.enrich.content_type")

# The confidence below which metadatarr takes the answer of classify_video for
# a guess.
STATED_CONFIDENCE = 0.65


@lru_cache(maxsize=None)
def _classifier():
    """``classify_video``, or ``None`` and one warning when it cannot load."""
    try:
        from mediavocab.text import classify_video
    except ImportError as error:
        LOG.warning("%s is not installed: content-type enrichment skipped", error.name)
        return None
    return classify_video


def classifier_available() -> bool:
    return _classifier() is not None


def classify_youtube_row(row: dict) -> Optional[ContentTypeBlock]:
    """The media type of a raw YouTube row, or ``None`` when it is not known."""
    classify = _classifier()
    if classify is None:
        return None
    try:
        result = classify(
            title=row.get("title") or "",
            description=row.get("description") or "",
            length=int(row.get("duration") or 0),
            is_live=bool(row.get("is_live")),
            channel_tags=row.get("tags") or [],
        )
    except Exception:
        LOG.exception("classify_video crashed on row")
        return None
    if result.media_type is None or result.confidence < STATED_CONFIDENCE:
        return None
    return ContentTypeBlock(label=result.media_type.value, confidence=result.confidence)
