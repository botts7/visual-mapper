"""
Page Skip - Leave out the pages of a flow that have nothing to read

A step may only be left out if the steps after it still run on the screen they
were recorded on. Whether a tap opens a page isn't recorded, so in the middle of
a flow only a complete visit is left out: a tap from the first page, and the
"go back" that undoes it. That also needs the flow to really start on that page.
"""

from typing import Optional, Sequence, Set

# After these the screen no longer depends on the steps before
RESETS = {"launch_app", "restart_app", "go_home"}

# These can open any number of pages
NESTED = {"conditional", "execute_action", "loop"}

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


def steps_to_skip(
    steps: Sequence, idle: Set[int], resets_app: bool = True
) -> Set[int]:
    """
    Indexes of the steps to leave out.

    Args:
        steps: The steps of the flow
        idle: Indexes of the capture steps without a sensor that is due
        resets_app: Whether the app is closed first if the flow starts by opening it
    """
    skip = set(idle)
    returns = _returns_to_first_page(steps)
    start = 0
    for i in range(len(steps) + 1):
        if i == len(steps) or steps[i].step_type in RESETS:
            on_first_page = returns or _restarts_app(steps, start - 1, resets_app)
            skip |= _skip_between_resets(steps, idle, start, i, on_first_page)
            start = i + 1
    return skip


def _restarts_app(steps: Sequence, i: int, resets_app: bool) -> bool:
    """Whether the app is on its first page after step i, wherever it was before"""
    if i < 0:
        return False
    if steps[i].step_type == "restart_app":
        return True
    # Opening an app does nothing if it already shows the expected screen, which
    # in many apps is the same for every page. Later in a flow the app may also
    # come back from the background on the page where it was.
    return (
        i == 0
        and resets_app
        and steps[i].step_type == "launch_app"
        and not getattr(steps[i], "expected_activity", None)
        and not getattr(steps[i], "screen_activity", None)
    )


def _returns_to_first_page(steps: Sequence) -> bool:
    """Whether the flow leaves every page it opens, so the next run starts there too"""
    open_pages = 0
    for step in steps:
        kind = step.step_type
        if kind in NESTED:
            return False
        if kind in RESETS:
            if open_pages:
                return False
        elif kind == "go_back":
            open_pages = max(0, open_pages - 1)
        elif kind not in STAYS_ON_PAGE:
            open_pages += 1
    return not open_pages


def _skip_between_resets(
    steps: Sequence, idle: Set[int], start: int, end: int, on_first_page: bool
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
    opens_app = steps[0].step_type in RESETS
    if tail == start and not opens_app and end == len(steps):
        # Nothing to do at all, and the next run starts on the same page
        return set(range(start, end))
    if not opens_app and not _returns_to_first_page(steps):
        # The next run starts where this one ends, such as on another tab
        tail = end
    elif tail > start:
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
            if on_first_page and not open_pages:
                visit_end = _visit_end(steps, i, tail, optional)
            if visit_end is not None and _only_reads(steps, idle, i, visit_end):
                skip.update(range(i, visit_end + 1))
                i = visit_end + 1
                continue
            open_pages += 1
        elif kind == "go_back":
            open_pages = max(0, open_pages - 1)
        elif kind in NESTED:
            on_first_page = False  # No longer known
        elif kind not in STAYS_ON_PAGE:
            open_pages += 1
        i += 1

    if last_idle < tail:
        return skip

    idle_tail: Set[int] = set()
    open_pages = 0  # Taps that were left out and not undone
    swiped = False
    for i in range(tail, end):
        kind = steps[i].step_type
        swiped = swiped or kind == "swipe"
        if kind == "go_back" and not open_pages:
            if swiped:
                # It may close what the swipe opened, so keep them together
                return skip
            continue  # Leaves the page the flow started on
        if kind == "tap":
            open_pages += 1
        elif kind == "go_back":
            open_pages -= 1
        idle_tail.add(i)
    return skip | idle_tail


def _only_reads(steps: Sequence, idle: Set[int], tap: int, end: int) -> bool:
    """Whether every tap and swipe of a visit leads to something to read"""
    last_read = max((k for k in idle if tap < k < end), default=tap)
    return last_read > tap and not any(
        steps[i].step_type in {"tap", "swipe"} for i in range(last_read, end)
    )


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
