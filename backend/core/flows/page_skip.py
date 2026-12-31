"""
Page Skip - Leave out the pages of a flow that have nothing to read

A step may only be left out if the steps after it still run on the screen they
were recorded on. Whether a tap opens a page isn't recorded, so in the middle of
a flow only a complete visit is left out: a tap from the first page, and the
"go back" that undoes it.
"""

from typing import Optional, Sequence, Set

# After these the screen no longer depends on the steps before
RESETS = {"launch_app", "restart_app", "go_home"}

# These never open a page. Any other step may, also an action or a condition.
STAYS_ON_PAGE = {
    "capture_sensors",
    "ensure_screen_on",
    "increment",
    "pull_refresh",
    "screenshot",
    "set_variable",
    "stitch_capture",
    "swipe",
    "validate_screen",
    "wait",
    "wake_screen",
}


def steps_to_skip(steps: Sequence, idle: Set[int]) -> Set[int]:
    """
    Indexes of the steps to leave out.

    Args:
        steps: The steps of the flow
        idle: Indexes of the capture steps without a sensor that is due
    """
    skip = set(idle)
    start = 0
    for i in range(len(steps) + 1):
        if i == len(steps) or steps[i].step_type in RESETS:
            skip |= _skip_between_resets(steps, idle, start, i)
            start = i + 1
    return skip


def _skip_between_resets(
    steps: Sequence, idle: Set[int], start: int, end: int
) -> Set[int]:
    last_idle = max((i for i in idle if start <= i < end), default=None)
    if last_idle is None:
        return set()

    def optional(i: int) -> bool:
        """Whether the step only serves to reach or leave a page"""
        kind = steps[i].step_type
        # A tap or swipe with no page after it is there for what it does
        return (
            i in idle
            or kind in {"wait", "go_back"}
            or (kind in {"tap", "swipe"} and i < last_idle)
        )

    # From here on nothing has to run
    tail = end
    while tail > start and optional(tail - 1):
        tail -= 1
    if tail > start:
        # The next run may start on the page where this one ends, so a "go back"
        # that may belong to a page that did open has to run
        backs = [i for i in range(tail, end) if steps[i].step_type == "go_back"]
        tail = max(backs, default=tail - 1) + 1

    skip: Set[int] = set()
    open_pages = 0  # Pages that did open and were not left
    i = start
    while i < tail:
        kind = steps[i].step_type
        if kind == "tap":
            visit_end = None
            if not open_pages:
                visit_end = _visit_end(steps, i, tail, optional)
            if visit_end is not None and any(i < k < visit_end for k in idle):
                skip.update(range(i, visit_end + 1))
                i = visit_end + 1
                continue
            open_pages += 1
        elif kind == "go_back":
            open_pages = max(0, open_pages - 1)
        elif kind not in STAYS_ON_PAGE:
            open_pages += 1
        i += 1

    if last_idle < tail:
        return skip

    open_pages = 0  # Taps that were left out and not undone
    for i in range(tail, end):
        kind = steps[i].step_type
        if kind == "go_back" and not open_pages:
            continue  # Leaves the page the flow started on
        if kind == "tap":
            open_pages += 1
        elif kind == "go_back":
            open_pages -= 1
        skip.add(i)
    return skip


def _visit_end(steps: Sequence, tap: int, end: int, optional) -> Optional[int]:
    """The "go back" that undoes a tap, if only optional steps are in between"""
    open_pages = 0
    for i in range(tap, end):
        if not optional(i):
            return None
        kind = steps[i].step_type
        if kind == "tap":
            open_pages += 1
        elif kind == "go_back":
            open_pages -= 1
            if not open_pages:
                return i
    return None
