"""
Strict taps (issue #27): tap the right element or nothing.

A normal tap falls back to stored coordinates when its element is missing. For
a button with a real effect, such as starting a car's climate control, that can
press something else. A tap step with "strict": true

- needs exactly one element matching everything given in "element",
- needs nothing else that can be pressed on top of its centre,
- looks again right before the tap, until two UI dumps in a row agree on the
  position, and
- never uses stored coordinates, bounds or paths.

If any of that fails, StrictTapError ends the step, the steps around it and the
flow, because the following steps may rely on the screen it should have opened.
"""

from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from utils import element_matcher, tapped_element

# Two dumps are enough when nothing moves. The others allow for an animation.
MAX_DUMPS = 4


class StrictTapError(Exception):
    def __init__(self, reason: str):
        super().__init__(f"Strict tap: {reason}")


def contains_strict_tap(steps: Iterable) -> bool:
    """
    Also looks inside conditionals and loops.

    A step that must open a certain screen counts too, such as a learned Back.
    """
    return any(
        getattr(step, "strict", False)
        or getattr(step, "target_screen_id", None)
        or contains_strict_tap(getattr(step, "true_steps", None) or [])
        or contains_strict_tap(getattr(step, "false_steps", None) or [])
        or contains_strict_tap(getattr(step, "loop_steps", None) or [])
        for step in steps
    )


def _is_covered(ui_elements, element: Dict[str, Any], x: int, y: int) -> bool:
    """
    True if a tap here presses a control on top of the element or inside it.

    For example a bottom bar over a scrolled list, or a button on a card.
    """
    pressed = tapped_element.pressed_at(ui_elements, x, y)
    if pressed is None or ui_elements[pressed].get("bounds") == element["bounds"]:
        return False
    # Later elements are on top. An earlier one is what holds this element.
    return pressed > next(i for i, e in enumerate(ui_elements) if e is element)


async def locate(
    adb_bridge,
    device_id: str,
    spec: Optional[Dict[str, Any]],
    check_screen: Optional[Callable[[List[Dict[str, Any]]], Awaitable[None]]] = None,
) -> Tuple[int, int]:
    """
    Centre of the element. Raises StrictTapError if there is any doubt.

    check_screen gets every UI dump that is used and raises if it shows the
    wrong screen.
    """
    previous = None
    for _ in range(MAX_DUMPS):
        try:
            # Never a cached dump: it can be older than the last tap
            ui_elements = await adb_bridge.get_ui_elements(
                device_id, force_refresh=True, bounds_only=False
            )
        except Exception as e:
            raise StrictTapError(f"could not read the screen: {e}") from e
        if check_screen:
            await check_screen(ui_elements)

        element, reason = element_matcher.find_unique(ui_elements, spec)
        if element is None:
            raise StrictTapError(reason)
        if element.get("enabled") is False:
            raise StrictTapError("element is disabled")
        bounds = element.get("bounds") or {}
        if not (bounds.get("width", 0) > 0 and bounds.get("height", 0) > 0):
            raise StrictTapError("element has no usable position")

        x = int(bounds["x"] + bounds["width"] / 2)
        y = int(bounds["y"] + bounds["height"] / 2)
        if _is_covered(ui_elements, element, x, y):
            raise StrictTapError("something else would get the tap")

        if bounds == previous:
            return x, y
        previous = bounds
    raise StrictTapError("element keeps moving")
