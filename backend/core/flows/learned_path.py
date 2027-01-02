"""
Replay a learned navigation path: tap the right element or nothing.

The navigation graph stores where the user once tapped. Repeating those
coordinates is unsafe: in a car app the same spot can hold a real control, such
as starting the climate. So for every step on the path

- the phone must show the screen the step was learned on,
- a tap needs exactly one element matching the learned one, and goes to where
  that element is now. Stored coordinates are never used, and
- the next step only runs once the screen it should open is there.

If any of that fails, the replay stops. Steps that can't be checked are left out
when looking for a path (see can_replay).
"""

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from ml_components.navigation_models import compute_screen_id, extract_ui_landmarks
from utils import element_matcher, strict_tap

logger = logging.getLogger(__name__)

# How long a screen may take to appear. Reading it takes 1 to 2 seconds more.
_POLLS = 6
_POLL_INTERVAL = 0.5  # seconds

_KEYCODES = {"go_back": 4, "go_home": 3}


class ReplayStopped(Exception):
    """The rest of the path must not run."""


def same_activity(a: Optional[str], b: Optional[str], package: str) -> bool:
    """Compare activity names in any of the spellings Android and flows use."""

    def full(name):
        name = name.split("/")[-1]
        return package + name if name.startswith(".") else name

    if not a or not b:
        return False
    a, b = full(a), full(b)
    if "." not in a or "." not in b:  # Only the class name is known
        return a.split(".")[-1] == b.split(".")[-1]
    return a == b


def tap_spec(action) -> Dict[str, Any]:
    return {
        "resource_id": action.element_resource_id,
        "text": action.element_text,
        "class": action.element_class,
        "content_desc": action.element_content_desc,
    }


def can_replay(graph, transition) -> bool:
    """
    Whether this step can be checked before it runs.

    Back and Home are safe anywhere. Everything else needs a screen known by more
    than its activity, because tabs often share one, and a tap needs an element.
    """
    source = graph.screens.get(transition.source_screen_id)
    if source is None or transition.target_screen_id not in graph.screens:
        return False
    return _can_check(transition.action, source)


def _can_check(action, source) -> bool:
    if action.action_type in _KEYCODES:
        return True
    if not source.ui_landmarks:
        return False
    if action.action_type == "tap":
        return element_matcher.identifies(tap_spec(action))
    if action.action_type == "swipe":
        return None not in (
            action.start_x,
            action.start_y,
            action.end_x,
            action.end_y,
        )
    return action.action_type == "keyevent" and bool(action.keycode)


class Screen:
    """What the phone shows right now."""

    def __init__(self, package: str, activity: str, elements: List[Dict[str, Any]]):
        self.package = package
        self.activity = activity
        self.landmarks = extract_ui_landmarks(elements)

    @property
    def screen_id(self) -> str:
        return compute_screen_id(self.activity, self.landmarks)

    def shows(self, node) -> bool:
        """
        True if this can be the learned screen.

        A screen learned without landmarks is known by its activity only.
        """
        if not same_activity(self.activity, node.activity, self.package):
            return False
        learned = node.ui_landmarks
        return not learned or (
            compute_screen_id("", learned) == compute_screen_id("", self.landmarks)
        )


async def read_screen(
    adb_bridge, device_id: str, package: str, elements: Optional[List] = None
) -> Optional[Screen]:
    """The current screen, or None if it is unreadable or another app's."""
    try:
        if elements is None:
            # Never a cached dump: it can be older than the last tap
            elements = await adb_bridge.get_ui_elements(
                device_id, force_refresh=True, bounds_only=False
            )
        current = await adb_bridge.get_current_activity(device_id, as_dict=True)
    except Exception as e:
        logger.debug(f"[LearnedPath] Could not read the screen: {e}")
        return None
    if not current or current.get("package") != package or not current.get("activity"):
        return None
    return Screen(package, current["activity"], elements or [])


async def _wait_for(
    adb_bridge, device_id: str, package: str, is_shown: Callable[[Screen], bool]
) -> Optional[Screen]:
    for poll in range(_POLLS):
        if poll:
            await asyncio.sleep(_POLL_INTERVAL)
        screen = await read_screen(adb_bridge, device_id, package)
        if screen and is_shown(screen):
            return screen
    return None


async def _perform(
    adb_bridge, device_id: str, package: str, action, source, before_input
) -> None:
    kind = action.action_type
    if kind == "tap":

        async def still_there(elements):
            # The screen may have changed since it was last checked
            screen = await read_screen(adb_bridge, device_id, package, elements)
            if screen is None or not screen.shows(source):
                raise ReplayStopped("the screen changed before the tap")

        x, y = await strict_tap.locate(
            adb_bridge, device_id, tap_spec(action), still_there
        )
        before_input()
        await adb_bridge.tap(device_id, x, y)
    elif kind == "swipe":
        before_input()
        await adb_bridge.swipe(
            device_id,
            action.start_x,
            action.start_y,
            action.end_x,
            action.end_y,
            duration=300,
        )
    else:
        before_input()
        await adb_bridge.keyevent(device_id, _KEYCODES.get(kind, action.keycode))


async def run_step(
    adb_bridge,
    device_id: str,
    package: str,
    action,
    source,
    target,
    is_reached: Optional[Callable[[Screen], bool]] = None,
    before_input: Callable[[], None] = lambda: None,
) -> bool:
    """
    One learned step, from the screen `source` to the screen `target`.

    Args:
        is_reached: What counts as arriving, if not the exact target screen
        before_input: Called right before the phone gets the tap, swipe or key

    Returns:
        Whether the screen it should open is there

    Raises:
        ReplayStopped, StrictTapError: Nothing was sent to the phone
    """
    if not _can_check(action, source):
        raise ReplayStopped("it can't be checked")
    screen = await _wait_for(adb_bridge, device_id, package, lambda s: s.shows(source))
    if screen is None:
        raise ReplayStopped("not on the screen it was learned on")
    if screen.shows(target):
        raise ReplayStopped("can't tell this screen from the next one")
    await _perform(adb_bridge, device_id, package, action, source, before_input)
    is_shown = is_reached or (lambda s: s.shows(target))
    return await _wait_for(adb_bridge, device_id, package, is_shown) is not None


async def replay(
    adb_bridge,
    navigation_manager,
    device_id: str,
    package: str,
    path,
    is_reached: Optional[Callable[[Screen], bool]] = None,
) -> bool:
    """
    Follow a path from find_path() or find_best_path().

    Args:
        is_reached: What counts as arriving at the end, if not the exact screen
            that was learned

    Returns:
        True only if the end of the path was reached
    """
    graph = navigation_manager.get_graph(package)
    if not graph or not path or not path.transitions:
        return False

    count = len(path.transitions)
    for number, transition in enumerate(path.transitions, 1):
        source = graph.screens.get(transition.source_screen_id)
        target = graph.screens.get(transition.target_screen_id)
        try:
            if not can_replay(graph, transition):
                raise ReplayStopped("it can't be checked")
            arrived = await run_step(
                adb_bridge,
                device_id,
                package,
                transition.action,
                source,
                target,
                is_reached if number == count else None,
            )
        except (ReplayStopped, strict_tap.StrictTapError) as e:
            logger.warning(f"[LearnedPath] Step {number}/{count} not run: {e}")
            return False
        except Exception as e:
            logger.error(f"[LearnedPath] Step {number}/{count} failed: {e}")
            return False

        navigation_manager.update_transition_stats(
            package, transition.transition_id, success=arrived
        )
        if not arrived:
            logger.warning(
                f"[LearnedPath] Step {number}/{count} did not open the expected screen"
            )
            return False
    return True


def find_path(navigation_manager, package: str, source_id: str, target_id: str):
    """Cheapest path that can be replayed, or None."""
    graph = navigation_manager.get_graph(package)
    return graph and navigation_manager.find_path(
        package, source_id, target_id, usable=lambda t: can_replay(graph, t)
    )


def find_best_path(navigation_manager, package: str, screen: Screen, is_target):
    """Cheapest path from the current screen to any learned screen is_target accepts."""
    graph = navigation_manager.get_graph(package)
    if not graph:
        return None
    sources = [sid for sid, node in graph.screens.items() if screen.shows(node)]
    targets = [sid for sid, node in graph.screens.items() if is_target(sid, node)]
    paths = [
        find_path(navigation_manager, package, source, target)
        for source in sources
        for target in targets
        if source != target
    ]
    return min(
        (p for p in paths if p and p.transitions),
        key=lambda p: p.total_cost,
        default=None,
    )
