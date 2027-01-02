"""
Anchored value selector (issue #27).

Reads a value from inside the container that holds an anchor label, using only
the UI tree it is given (the same snapshot used for extraction, so the anchor
is rechecked right before the value is read).

Example (SEAT overview): the battery card holds "Laden", "57", "%", "135",
"km"; a weekly card elsewhere holds "999", "km". With

    anchor_text="Laden", before_text="km"

the container is the parent of "Laden", the marker is the "km" node inside it,
and the value is the sibling immediately before the marker: "135". The weekly
"999 km" is outside the container and never considered.

Fails instead of guessing: no anchor, no marker or no value gives an error,
and more than one distinct candidate gives "ambiguous". If the number node is
missing but its unit is not, the node before "km" can be another unit ("%").
Set value_pattern (e.g. "[0-9.,]+") to reject such a node: the whole text of the
value node must match it.

UI elements are the dicts from ADBBridge.get_ui_elements(): "path" like
"0/2/1", "parent_path", "sibling_index", "text", "content_desc".
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator


class AnchoredSelector(BaseModel):
    """Stored on SensorSource.anchored."""

    anchor_text: str = Field(..., min_length=1, description="Label that identifies the container")
    anchor_match: str = Field("exact", description="exact | contains (case-insensitive)")
    levels_up: int = Field(
        1, ge=1, le=10, description="Container = this many levels above the anchor"
    )
    before_text: Optional[str] = Field(
        None, description="Value is the sibling immediately before this node (e.g. a unit)"
    )
    after_text: Optional[str] = Field(
        None, description="Value is the sibling immediately after this node (e.g. a label)"
    )
    value_pattern: Optional[str] = Field(
        None, min_length=1, description="Regex the whole value text must match"
    )

    @model_validator(mode="after")
    def _one_marker(self):
        if bool(self.before_text) == bool(self.after_text):
            raise ValueError("set exactly one of before_text or after_text")
        if self.anchor_match not in ("exact", "contains"):
            raise ValueError("anchor_match must be 'exact' or 'contains'")
        if self.value_pattern:
            try:
                re.compile(self.value_pattern)
            except re.error as e:
                raise ValueError(f"value_pattern is not a valid regex: {e}") from e
        return self


@dataclass
class AnchoredResult:
    element: Optional[Dict[str, Any]] = None
    error: Optional[str] = None  # see resolve()

    @property
    def found(self) -> bool:
        return self.element is not None

    @property
    def text(self) -> str:
        if not self.element:
            return ""
        return element_text(self.element)


def _norm(value: Optional[str]) -> str:
    return " ".join((value or "").split()).casefold()


def element_text(element: Dict[str, Any]) -> str:
    """Visible text, falling back to the accessibility description."""
    return (element.get("text") or element.get("content_desc") or "").strip()


def _matches(element: Dict[str, Any], wanted: str, mode: str = "exact") -> bool:
    want = _norm(wanted)
    for field in ("text", "content_desc"):
        have = _norm(element.get(field))
        if not have:
            continue
        if have == want or (mode == "contains" and want in have):
            return True
    return False


def _path(element: Dict[str, Any]) -> Optional[List[str]]:
    path = element.get("path")
    if path is None:
        return None
    return [p for p in str(path).split("/") if p != ""]


def _container(element: Dict[str, Any], levels_up: int) -> Optional[str]:
    parts = _path(element)
    if parts is None or len(parts) <= levels_up:
        return None
    return "/".join(parts[:-levels_up])


def _inside(element: Dict[str, Any], container: str) -> bool:
    path = element.get("path")
    return path is not None and str(path).startswith(container + "/")


def resolve(ui_elements: List[Dict[str, Any]], selector: AnchoredSelector) -> AnchoredResult:
    """Errors: anchor_not_found, marker_not_found, value_not_found,
    value_pattern_mismatch (only nodes failing value_pattern), ambiguous."""
    anchors = [
        e for e in ui_elements if _matches(e, selector.anchor_text, selector.anchor_match)
    ]
    if not anchors:
        return AnchoredResult(error="anchor_not_found")

    # Keep only the deepest matches. Merged accessibility labels often repeat
    # the anchor on an ancestor (a card row with content_desc "Laden"); using
    # that ancestor's container would widen the search into other cards.
    anchor_paths = [str(a.get("path")) for a in anchors if a.get("path") is not None]
    anchors = [
        a
        for a in anchors
        if not any(
            other.startswith(str(a.get("path")) + "/") for other in anchor_paths
        )
    ]

    containers = []
    for anchor in anchors:
        container = _container(anchor, selector.levels_up)
        if container is not None and container not in containers:
            containers.append(container)
    if not containers:
        return AnchoredResult(error="anchor_not_found")

    marker_text = selector.before_text or selector.after_text
    offset = -1 if selector.before_text else 1

    # Index siblings once: (parent_path, sibling_index) -> element
    by_position = {
        (e.get("parent_path"), e.get("sibling_index")): e
        for e in ui_elements
        if e.get("sibling_index") is not None
    }

    markers_seen = False
    pattern_rejected = False
    candidates: Dict[Any, Dict[str, Any]] = {}
    for container in containers:
        for marker in ui_elements:
            if not _inside(marker, container) or not _matches(marker, marker_text):
                continue
            markers_seen = True
            index = marker.get("sibling_index")
            if index is None:
                continue
            value = by_position.get((marker.get("parent_path"), index + offset))
            if value is None or not element_text(value):
                continue
            if selector.value_pattern and not re.fullmatch(
                selector.value_pattern, element_text(value)
            ):
                pattern_rejected = True
                continue
            key = value.get("path") or id(value)
            candidates[key] = value

    if not markers_seen:
        return AnchoredResult(error="marker_not_found")
    if not candidates:
        return AnchoredResult(
            error="value_pattern_mismatch" if pattern_rejected else "value_not_found"
        )
    if len(candidates) > 1:
        return AnchoredResult(error="ambiguous")
    return AnchoredResult(element=next(iter(candidates.values())))
