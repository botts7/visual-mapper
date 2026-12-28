"""Learned navigation taps: the right element on the right screen, or nothing.

Uses the real NavigationManager and replay against a fake phone, no real device.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.flows import learned_path  # noqa: E402
from core.flows.flow_executor import FlowExecutor  # noqa: E402
from core.navigation_manager import NavigationManager  # noqa: E402
from ml_components.navigation_models import (  # noqa: E402
    LearnTransitionRequest,
    TransitionAction,
)

PKG = "com.example.car"
MAIN = f"{PKG}.MainActivity"
STATUS = f"{PKG}.StatusActivity"
DETAIL = f"{PKG}.DetailActivity"


def el(text="", desc="", rid="", at=(0, 0), enabled=True, cls="android.widget.Button"):
    return {
        "text": text,
        "content_desc": desc,
        "resource_id": rid,
        "class": cls,
        "enabled": enabled,
        "bounds": {"x": at[0], "y": at[1], "width": 100, "height": 50},
    }


def title(text):
    return el(text=text, rid="app:id/title", cls="android.widget.TextView")


# Each screen: activity and elements
HOME = (MAIN, [title("Car"), el(text="Status", at=(100, 400))])
CLIMATE_TAB = (MAIN, [title("Climate"), el(text="Start", at=(100, 400))])
STATUS_PAGE = (STATUS, [title("Status"), el(desc="Details", at=(100, 800))])
DETAIL_PAGE = (DETAIL, [title("Details")])
# Centres of the two buttons above
TAP_STATUS = ("tap", 150, 425)
TAP_DETAILS = ("tap", 150, 825)


class Phone:
    """Shows one screen. `moves` maps an input to the screen it opens."""

    def __init__(self, screen, moves=None, package=PKG):
        self.screen = screen
        self.moves = moves or {}
        self.package = package
        self.log = []
        self.fresh = []

    def _input(self, *entry):
        self.log.append(entry)
        self.screen = self.moves.get(entry, self.screen)

    async def get_ui_elements(self, _device, force_refresh=False, bounds_only=False):
        self.fresh.append(force_refresh and not bounds_only)
        return self.screen[1]

    async def get_current_activity(self, _device, as_dict=False):
        activity = self.screen[0]
        if as_dict:
            return {"package": self.package, "activity": activity, "full_name": ""}
        return f"{self.package}/{activity}"

    async def tap(self, _device, x, y):
        self._input("tap", x, y)

    async def swipe(self, _device, *points, duration=0):
        self._input("swipe", *points)

    async def keyevent(self, _device, code):
        self._input("key", code)

    async def launch_app(self, _device, package):
        self._input("launch", package)
        return True

    async def stop_app(self, _device, package):
        self._input("stop", package)

    async def start_activity(self, _device, component):
        self._input("start", component)
        return False


@pytest.fixture
def nav(tmp_path):
    return NavigationManager(str(tmp_path))


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("asyncio.sleep", AsyncMock()):
        yield


def learn(nav, before, after, **action):
    action.setdefault("action_type", "tap")
    assert nav.learn_from_transition(
        LearnTransitionRequest(
            before_activity=before[0],
            before_package=PKG,
            before_ui_elements=before[1],
            after_activity=after[0],
            after_package=PKG,
            after_ui_elements=after[1],
            action=TransitionAction(**action),
        )
    )


def learn_both(nav):
    learn(nav, HOME, STATUS_PAGE, x=150, y=425, element_text="Status")
    learn(nav, STATUS_PAGE, DETAIL_PAGE, x=1, y=1, element_content_desc="Details")


def follow(nav, phone, target=DETAIL):
    async def go():
        screen = await learned_path.read_screen(phone, "device", PKG)
        path = learned_path.find_best_path(
            nav, PKG, screen, lambda _, n: n.activity == target
        )
        return await learned_path.replay(phone, nav, "device", PKG, path)

    return asyncio.run(go())


def replay_first(nav, phone):
    """Replay the first learned step without looking for a path."""
    path = SimpleNamespace(transitions=nav.get_graph(PKG).transitions[:1])
    return asyncio.run(learned_path.replay(phone, nav, "device", PKG, path))


def test_follows_the_path_and_taps_where_the_elements_are_now(nav):
    learn_both(nav)
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE, TAP_DETAILS: DETAIL_PAGE})
    assert follow(nav, phone) is True
    # The second tap was learned at (1, 1)
    assert phone.log == [TAP_STATUS, TAP_DETAILS]
    assert all(phone.fresh)


def test_stops_when_a_tap_opens_the_wrong_screen(nav):
    learn_both(nav)
    phone = Phone(HOME, {TAP_STATUS: CLIMATE_TAB})
    assert follow(nav, phone) is False
    assert phone.log == [TAP_STATUS]
    assert nav.get_graph(PKG).transitions[0].last_success is False


def test_last_tap_opening_the_wrong_screen_is_a_failure(nav):
    learn_both(nav)
    phone = Phone(HOME, {TAP_STATUS: CLIMATE_TAB})
    assert follow(nav, phone, STATUS) is False
    assert phone.log == [TAP_STATUS]


def test_another_tab_of_the_same_activity_is_another_screen(nav):
    learn_both(nav)
    phone = Phone(CLIMATE_TAB)
    assert follow(nav, phone) is False
    assert phone.log == []


@pytest.mark.parametrize(
    "button",
    [
        [],
        [el(text="Status now", at=(100, 400))],
        [el(text="Status"), el(text="Status", at=(0, 200))],
        [el(text="Status", at=(100, 400), enabled=False)],
    ],
    ids=["missing", "other label", "two matches", "disabled"],
)
def test_no_tap_without_one_exact_match(nav, button):
    learn_both(nav)
    phone = Phone((MAIN, [title("Car")] + button))
    assert follow(nav, phone) is False
    assert phone.log == []


def test_tap_learned_without_an_element_is_never_repeated(nav):
    learn(nav, HOME, STATUS_PAGE, x=150, y=425)
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    assert follow(nav, phone, STATUS) is False
    assert phone.log == []


def test_class_alone_does_not_identify_an_element(nav):
    learn(nav, HOME, STATUS_PAGE, x=150, y=425, element_class="android.widget.Button")
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    assert follow(nav, phone, STATUS) is False
    assert phone.log == []


def test_no_tap_in_another_app(nav):
    learn_both(nav)
    phone = Phone(HOME, package="com.other")
    assert replay_first(nav, phone) is False
    assert phone.log == []


def test_waits_for_a_slow_screen(nav):
    learn_both(nav)
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    phone.get_ui_elements = AsyncMock(
        side_effect=[HOME[1]] * 4 + [RuntimeError("dump failed"), []] + [STATUS_PAGE[1]]
    )
    assert follow(nav, phone, STATUS) is True
    assert phone.log == [TAP_STATUS]


def test_screen_learned_without_landmarks_is_known_by_its_activity(nav):
    learn(nav, HOME, (STATUS, []), element_text="Status")
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    assert follow(nav, phone, STATUS) is True


def test_no_tap_when_the_next_screen_looks_the_same(nav):
    learn(nav, HOME, (MAIN, []), element_text="Status")
    phone = Phone(HOME)
    assert replay_first(nav, phone) is False
    assert phone.log == []


SWIPE = dict(action_type="swipe", start_x=9, start_y=5, end_x=1, end_y=5)


def test_swipe_needs_a_recognised_screen(nav):
    learn(nav, HOME, STATUS_PAGE, **SWIPE)
    moves = {("swipe", 9, 5, 1, 5): STATUS_PAGE}
    assert follow(nav, Phone(HOME, moves), STATUS) is True
    phone = Phone(CLIMATE_TAB, moves)
    assert follow(nav, phone, STATUS) is False
    assert phone.log == []


@pytest.mark.parametrize(
    "action",
    [
        SWIPE,
        dict(element_text="Start"),
        dict(action_type="keyevent", keycode="KEYCODE_ENTER"),
    ],
    ids=["swipe", "tap", "key"],
)
def test_nothing_is_sent_from_a_screen_known_only_by_its_activity(nav, action):
    # The climate tab has the same activity, and a Start button
    learn(nav, (MAIN, []), STATUS_PAGE, **action)
    phone = Phone(CLIMATE_TAB)
    assert follow(nav, phone, STATUS) is False
    assert replay_first(nav, phone) is False
    assert phone.log == []


@pytest.mark.parametrize("change", ["tab", "app"])
def test_no_tap_when_the_screen_changes_while_looking(nav, change):
    learn(nav, HOME, STATUS_PAGE, element_text="Status")
    phone = Phone(HOME)
    dumps = []

    async def dump(_device, **_kw):
        dumps.append(1)
        if len(dumps) > 1:  # The first one is the screen check
            if change == "app":
                phone.package = "com.other"
            else:
                phone.screen = (MAIN, [title("Climate"), HOME[1][1]])
        return phone.screen[1]

    phone.get_ui_elements = dump
    assert replay_first(nav, phone) is False
    assert phone.log == []


def test_relearned_tap_replaces_one_without_an_element(nav):
    learn(nav, HOME, STATUS_PAGE, x=150, y=425)
    learn(nav, HOME, STATUS_PAGE, x=150, y=425, element_text="Status")
    learn(nav, HOME, STATUS_PAGE, x=150, y=425)
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    assert len(nav.get_graph(PKG).transitions) == 1
    assert follow(nav, phone, STATUS) is True


def test_unusable_tap_does_not_hide_a_good_one(nav):
    for _ in range(5):  # Used more often, so it would be preferred
        learn(nav, HOME, STATUS_PAGE, x=9, y=9)
    learn(nav, HOME, STATUS_PAGE, x=150, y=425, element_text="Status")
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    assert follow(nav, phone, STATUS) is True


def test_back_key_is_replayed(nav):
    learn(nav, STATUS_PAGE, HOME, action_type="go_back")
    phone = Phone(STATUS_PAGE, {("key", 4): HOME})
    assert follow(nav, phone, MAIN) is True


@pytest.mark.parametrize(
    "a, b, same",
    [
        (f"{PKG}/.MainActivity", MAIN, True),
        (f"{PKG}/{MAIN}", ".MainActivity", True),
        ("MainActivity", MAIN, True),
        (f"{PKG}.OldMainActivity", MAIN, False),
        ("com.other.MainActivity", MAIN, False),
        (None, MAIN, False),
    ],
)
def test_same_activity(a, b, same):
    assert learned_path.same_activity(a, b, PKG) is same


# ---------- the executor's own recovery paths ----------


def executor(nav, phone):
    ex = object.__new__(FlowExecutor)
    ex.adb_bridge = phone
    ex.navigation_manager = nav
    return ex


def test_launch_recovery_uses_the_checked_path(nav):
    learn_both(nav)
    phone = Phone(HOME, {TAP_STATUS: STATUS_PAGE})
    ex = executor(nav, phone)
    current, wanted = f"{PKG}/{MAIN}", f"{PKG}/{STATUS}"
    assert asyncio.run(ex._navigate_to_expected_screen("d", PKG, current, wanted))
    assert phone.log == [TAP_STATUS]


def test_launch_recovery_accepts_the_activity_when_values_changed(nav):
    learn(nav, STATUS_PAGE, HOME, element_content_desc="Details")
    now = (MAIN, [title("Car 2")])
    phone = Phone(STATUS_PAGE, {TAP_DETAILS: now})
    nav.get_graph(PKG).home_screen_id = list(nav.get_graph(PKG).screens)[1]
    ex = executor(nav, phone)
    current, wanted = f"{PKG}/{STATUS}", f"{PKG}/{MAIN}"
    assert asyncio.run(ex._navigate_to_expected_screen("d", PKG, current, wanted))
    assert phone.log == [TAP_DETAILS]  # And no Back key after it


def test_launch_recovery_does_not_tap_on_another_tab(nav):
    learn_both(nav)
    phone = Phone(CLIMATE_TAB)
    ex = executor(nav, phone)
    current, wanted = f"{PKG}/{MAIN}", f"{PKG}/{STATUS}"
    assert not asyncio.run(ex._navigate_to_expected_screen("d", PKG, current, wanted))
    assert [e[0] for e in phone.log] == ["start"]


@pytest.mark.parametrize(
    "after_restart, expected", [(HOME, [TAP_STATUS]), (CLIMATE_TAB, [])]
)
@pytest.mark.parametrize("method", ["navigate", "recover"])
def test_navigation_from_home_checks_the_screen(nav, after_restart, expected, method):
    learn_both(nav)
    graph = nav.get_graph(PKG)
    graph.home_screen_id, target = list(graph.screens)[:2]
    phone = Phone(
        DETAIL_PAGE, {("launch", PKG): after_restart, TAP_STATUS: STATUS_PAGE}
    )
    ex = executor(nav, phone)
    if method == "navigate":
        result = asyncio.run(ex._navigate_to_screen("d", target, PKG))
        assert result is bool(expected)
    else:
        step = SimpleNamespace(
            recovery_action="force_restart_app",
            package=PKG,
            expected_screen_id=target,
            navigation_required=False,
        )
        asyncio.run(ex._recover_from_state_mismatch("d", step))
    assert [e for e in phone.log if e[0] == "tap"] == expected
