"""
Work out which element a learned tap was meant for.

The teaching page and the companion app send a position and the elements that
were on the screen. A tap can only be repeated safely if it names its element
(see core/flows/learned_path.py), so that is looked up here when it is learned.

Nothing is named if there is doubt: the element must be the only one like it on
the screen, and tapping its centre must press the same control as the tap did.
"""

from typing import Any, Dict, List, Optional, Tuple

from utils import element_matcher

# A control taller than this part of the screen, such as a picture of the car, may
# do something else depending on where it is tapped
_TALL = 0.15

_KEYS = ("resource_id", "text", "content_desc", "class")


def _box(element: Dict[str, Any]) -> Optional[Tuple[int, int, int, int]]:
    bounds = element.get("bounds")
    if not isinstance(bounds, dict):
        return None
    x, y = bounds.get("x"), bounds.get("y")
    width, height = bounds.get("width") or 0, bounds.get("height") or 0
    if x is None or y is None or width <= 0 or height <= 0:
        return None
    return x, y, x + width, y + height


def _is_clickable(element: Dict[str, Any]) -> bool:
    # In an ADB dump "clickable" is also set on everything inside a button
    return bool(element.get("clickable_self", element.get("clickable")))


def pressed_at(elements: List[Dict[str, Any]], x: float, y: float) -> Optional[int]:
    """Index of the control at this point. Later elements are drawn on top."""
    for index in range(len(elements) - 1, -1, -1):
        box = _box(elements[index])
        if (
            box
            and _is_clickable(elements[index])
            and box[0] <= x < box[2]
            and box[1] <= y < box[3]
        ):
            return index
    return None


def _inside(inner, outer) -> bool:
    return (
        inner[0] >= outer[0]
        and inner[1] >= outer[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


def _spec(element: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k in _KEYS if (v := element_matcher.get(element, k))}


def _has_digit(spec: Dict[str, Any]) -> bool:
    label = spec.get("text", "") + spec.get("content_desc", "")
    return any(c.isdigit() for c in label)


def find(
    elements: Optional[List[Dict[str, Any]]], x: Optional[int], y: Optional[int]
) -> Optional[Dict[str, Any]]:
    """
    What identifies the control at this position, or None.

    Returns:
        Any of resource_id, text, content_desc and class. It is the control
        itself or a label inside it.
    """
    if not elements or x is None or y is None:
        return None
    pressed = pressed_at(elements, x, y)
    if pressed is None:
        return None
    outer = _box(elements[pressed])
    boxes = [b for b in map(_box, elements) if b]
    tall = _TALL * (max(b[3] for b in boxes) - min(b[1] for b in boxes))

    def is_tall(box):
        return box[3] - box[1] > tall

    found = []
    for element in elements[pressed:]:
        box = _box(element)
        if not box or not _inside(box, outer):
            continue
        if is_tall(outer) and (
            is_tall(box) or not (box[0] <= x < box[2] and box[1] <= y < box[3])
        ):
            continue
        spec = _spec(element)
        if element_matcher.find_unique(elements, spec)[0] is None:
            continue
        centre = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        if pressed_at(elements, *centre) == pressed:
            found.append(spec)
    # A label with a number, such as "312 km", probably changes
    return min(found, key=_has_digit, default=None)
