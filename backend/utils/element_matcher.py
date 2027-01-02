"""
Match UI elements by accessibility description (issue #27).

Some apps put the label of a button only in content_desc. A spec is the dict a
flow step already stores for an element. These keys are used here:

    content_desc          the whole description, exact and case-sensitive
    content_desc_pattern  regex, must match the whole description
    text, class, resource_id   exact (find_unique only)

Both content_desc keys compare the whole description, so "Klimatisierung"
never matches "Klimatisierung starten". Spaces around it are ignored. Some apps
put several lines in one description, so in a pattern "." also matches a line
break.

find_unique() fails instead of guessing: every key that is set must match, and
exactly one element may do so.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

CONDITION_PREFIX = "element_exists:"
# Condition key -> spec key
_CONDITION_KEYS = {
    "content-desc": "content_desc",
    "content-desc~": "content_desc_pattern",
}
# Keys that say which element is meant. class alone does not.
_IDENTIFYING = ("content_desc", "content_desc_pattern", "text", "resource_id")


def get(spec: Optional[Dict[str, Any]], key: str) -> Optional[str]:
    """Value of a spec key, also in the hyphenated spelling used by some steps."""
    spec = spec or {}
    return spec.get(key) or spec.get(key.replace("_", "-")) or None


def uses_content_desc(spec: Optional[Dict[str, Any]]) -> bool:
    return bool(get(spec, "content_desc") or get(spec, "content_desc_pattern"))


def content_desc_matches(element: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    """True if the description fits. Also true if the spec asks for none."""
    have = (element.get("content_desc") or "").strip()
    exact = get(spec, "content_desc")
    pattern = get(spec, "content_desc_pattern")
    if exact and have != exact.strip():
        return False
    if pattern and not (have and re.fullmatch(pattern, have, re.DOTALL)):
        return False
    return True


def identifies(spec: Optional[Dict[str, Any]]) -> bool:
    """True if the spec says which element is meant, not just what kind."""
    return any(get(spec, key) for key in _IDENTIFYING)


def find_unique(
    ui_elements: Optional[List[Dict[str, Any]]], spec: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The one element that matches every key in the spec, or (None, reason)."""
    if not identifies(spec):
        return None, "nothing to match on"

    def fits(element):
        return content_desc_matches(element, spec) and all(
            not get(spec, key) or element.get(key) == get(spec, key)
            for key in ("text", "class", "resource_id")
        )

    matches = [e for e in ui_elements or [] if fits(e)]
    if not matches:
        return None, "element not found"
    if len(matches) > 1:
        return None, f"{len(matches)} elements match, expected one"
    return matches[0], None


# ---------- sensors ----------


def source_spec(source) -> Optional[Dict[str, Any]]:
    """Spec for a sensor source, or None if it does not use content_desc."""
    spec = {
        "content_desc": getattr(source, "element_content_desc", None),
        "content_desc_pattern": getattr(source, "element_content_desc_pattern", None),
    }
    return spec if uses_content_desc(spec) else None


def sensor_uses_content_desc(sensor) -> bool:
    return bool(sensor) and source_spec(getattr(sensor, "source", None)) is not None


# ---------- conditions ----------


def condition_spec(condition: Optional[str]) -> Optional[Dict[str, Any]]:
    """Spec for "element_exists:content-desc=..." or "...content-desc~=...".

    None for every other condition.
    """
    if not condition or not condition.startswith(CONDITION_PREFIX):
        return None
    key, _, value = condition[len(CONDITION_PREFIX) :].partition("=")
    spec_key = _CONDITION_KEYS.get(key.strip())
    return {spec_key: value} if spec_key and value else None


# ---------- checks when saving ----------


def check_pattern(pattern: Optional[str]) -> None:
    if pattern:
        try:
            re.compile(pattern)
        except (re.error, TypeError) as e:
            raise ValueError(f"content_desc_pattern is not a valid regex: {e}") from e


def check_strict(spec: Optional[Dict[str, Any]]) -> None:
    if not identifies(spec):
        raise ValueError(
            "a strict tap needs an element with content_desc, "
            "content_desc_pattern, text or resource_id"
        )
