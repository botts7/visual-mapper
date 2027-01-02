"""
Fills freshness.source_time from an age label in the app (#26).

Opt-in: SensorDefinition.source_time_pattern is a regex for the label, e.g.
"Letzte Aktualisierung:.*|Soeben aktualisiert". If the label has words the age
parser does not know, put the age in a group: "Mein Auto (vor .*)". The label is
looked up in the same UI snapshot the value was read from. If it is not in that snapshot, or its
age is not certain, source_time is null rather than a guess.

source_time is the OLDEST moment the label allows, so a reading is never shown
as newer than it is. "vor 4 Minuten" read at 10:04 gives 09:59.
"""

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from utils.relative_age import AgeWindow, is_caption, parse_age

from . import freshness

logger = logging.getLogger(__name__)


def find_label(
    ui_elements: Optional[List[Dict[str, Any]]], pattern: str
) -> Tuple[Optional[str], Optional[AgeWindow]]:
    """(label text, age window). The window is None unless every matching label
    states the same age; a caption without a time next to it does not count."""
    regex = re.compile(pattern, re.IGNORECASE)
    labels: Dict[str, Optional[AgeWindow]] = {}
    stated: List[Optional[AgeWindow]] = []
    for element in ui_elements or []:
        for field in ("text", "content_desc"):
            text = " ".join((element.get(field) or "").split())
            match = regex.fullmatch(text) if text else None
            if not match:
                continue
            age_text = match.group(1) if regex.groups and match.group(1) else text
            if is_caption(age_text):
                labels.setdefault(text, None)
                continue
            labels[text] = parse_age(age_text)
            stated.append(labels[text])
    if not labels:
        return None, None
    if stated and None not in stated and len(set(stated)) == 1:
        return next(t for t, w in labels.items() if w is not None), stated[0]
    if len(stated) > 1:
        logger.warning("Source time labels disagree, source time left unknown")
    return next(iter(labels)), None


def merge(
    window: AgeWindow, observed_at: datetime, previous: Optional[datetime]
) -> datetime:
    """
    Each reading gives a rounded window. When it still allows the time already
    known, the later of the two lower bounds holds, so "vor 1 Stunde" does not
    move the time back. When the label is provably older than what was known,
    the older time is taken: the value now on screen is from then.
    """
    earliest = observed_at - window.oldest
    latest = observed_at - window.youngest
    if previous is None or latest < previous:
        return earliest
    return max(earliest, previous)


def uses_label(sensor) -> bool:
    """False for None and for sensors that do not read an age label."""
    return freshness.is_tracked(sensor) and bool(
        getattr(sensor, "source_time_pattern", None)
    )


def record_from_label(
    sensor, ui_elements: Optional[List[Dict[str, Any]]], observed_at: datetime
) -> None:
    """Call after a successful read. Does nothing without a pattern, so a reader
    that supplies source_time itself keeps control of it."""
    if not uses_label(sensor):
        return
    text, window = find_label(ui_elements, sensor.source_time_pattern)
    source_time = None
    if window is not None:
        source_time = merge(window, observed_at, freshness.known_source_time(sensor))
    freshness.record_source(sensor, source_time, text)
