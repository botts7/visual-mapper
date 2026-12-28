"""Smart Flows and learned taps: the element is named, checked, or not tapped."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from test_learned_path import (  # noqa: E402
    CLIMATE_TAB,
    DETAIL_PAGE,
    HOME,
    MAIN,
    PKG,
    STATUS_PAGE,
    TAP_DETAILS,
    TAP_STATUS,
    Phone,
    el,
    executor,
    learn,
    learn_both,
    nav,  # noqa: F401
    no_sleep,  # noqa: F401
    title,
)

from core.flows import smart_flow  # noqa: E402
from core.flows.flow_models import (  # noqa: E402
    FlowExecutionResult,
    FlowStep,
    SensorCollectionFlow,
)
from services.flow_service import FlowService  # noqa: E402
from utils import strict_tap, tapped_element  # noqa: E402

BACK = ("key", 4)


# ---------- generating ----------


def generate(nav):
    from routes import flows, navigation

    identity = SimpleNamespace(resolve_any_id=lambda device: device)
    deps = SimpleNamespace(data_dir="", sensor_manager=None)
    request = {"device_id": "device", "package_name": PKG}
    with patch.object(flows, "get_deps", lambda: deps), patch.object(
        navigation, "get_navigation_manager", lambda: nav
    ), patch(
        "services.device_identity.get_device_identity_resolver", lambda _: identity
    ):
        return asyncio.run(flows.generate_smart_flow(request))


def inputs(flow):
    return [s for s in flow["steps"] if s["step_type"] in ("tap", "go_back", "swipe")]


def set_home(nav, screen):
    nav.set_home_screen(PKG, *screen)


def test_taps_name_their_element_and_have_no_position(nav):
    learn_both(nav)
    set_home(nav, HOME)
    flow = generate(nav)["flow"]
    taps = inputs(flow)
    assert [t["element"] for t in taps] == [
        {"text": "Status"},
        {"content_desc": "Details"},
    ]
    assert all(t["strict"] and t["target_screen_id"] for t in taps)
    assert not any("x" in t or "y" in t for t in taps)
    FlowService._validate_flow_data(None, flow)
    SensorCollectionFlow(**flow)


def test_a_tap_without_an_element_is_left_out(nav):
    learn(nav, HOME, STATUS_PAGE, x=9, y=9)
    learn(nav, STATUS_PAGE, DETAIL_PAGE, x=1, y=1, element_content_desc="Details")
    set_home(nav, HOME)
    result = generate(nav)
    assert inputs(result["flow"]) == []
    # The screens behind it are not visited either
    assert sum("Teach this app again" in w for w in result["warnings"]) == 2
    shots = [s for s in result["flow"]["steps"] if s["step_type"] == "screenshot"]
    assert len(shots) == 1


def test_goes_back_to_reach_another_screen(nav):
    learn(nav, HOME, STATUS_PAGE, element_text="Status")
    learn(nav, STATUS_PAGE, HOME, action_type="go_back")
    learn(nav, HOME, DETAIL_PAGE, element_text="Status", x=5, y=5)
    set_home(nav, HOME)
    assert [s["step_type"] for s in inputs(generate(nav)["flow"])] == [
        "tap",
        "go_back",
        "tap",
    ]


def test_swipes_are_left_out(nav):
    points = dict(start_x=1, start_y=2, end_x=3, end_y=4)
    learn(nav, HOME, STATUS_PAGE, action_type="swipe", **points)
    set_home(nav, HOME)
    assert inputs(generate(nav)["flow"]) == []


def test_screens_from_before_teaching_again_are_ignored(nav):
    learn(nav, (HOME[0], []), (STATUS_PAGE[0], []), x=9, y=9)
    learn(nav, HOME, STATUS_PAGE, element_text="Status")
    set_home(nav, HOME)
    result = generate(nav)
    assert len(inputs(result["flow"])) == 1
    assert not any("Skipping" in w for w in result["warnings"])


# ---------- running ----------


def generated_steps(nav):
    learn_both(nav)
    learn(nav, DETAIL_PAGE, STATUS_PAGE, action_type="go_back")
    ids = list(nav.get_graph(PKG).screens)
    out = smart_flow.find_path(nav, PKG, ids[0], ids[2])
    back = smart_flow.find_path(nav, PKG, ids[2], ids[1])
    graph = nav.get_graph(PKG)
    steps = smart_flow.navigation_steps(graph, out)
    steps += smart_flow.navigation_steps(graph, back)
    return [FlowStep(**s) for s in steps if s["step_type"] != "wait"]


def new_result():
    return FlowExecutionResult(
        flow_id="f", success=False, executed_steps=0, execution_time_ms=0
    )


def run(nav, phone, steps, result=None):
    """Runs steps the way a flow does: stops at the first one that fails."""
    ex = executor(nav, phone)
    ex.step_handlers = {"tap": ex._execute_tap, "go_back": ex._execute_go_back}
    result = result or new_result()

    async def go():
        for step in steps:
            if not await ex._execute_step_with_retry("device", step, result):
                return False
        return True

    return asyncio.run(go())


def test_generated_steps_run(nav):
    moves = {TAP_STATUS: STATUS_PAGE, TAP_DETAILS: DETAIL_PAGE, BACK: STATUS_PAGE}
    phone = Phone(HOME, moves)
    assert run(nav, phone, generated_steps(nav)) is True
    assert phone.log == [TAP_STATUS, TAP_DETAILS, BACK]


def test_no_tap_on_another_tab_with_the_same_button(nav):
    steps = generated_steps(nav)
    phone = Phone((MAIN, [title("Climate"), HOME[1][1]]))
    assert run(nav, phone, steps) is False
    assert phone.log == []


def test_a_tap_that_opens_the_wrong_screen_is_not_repeated(nav):
    steps = generated_steps(nav)
    phone = Phone(HOME, {TAP_STATUS: CLIMATE_TAB})
    assert run(nav, phone, steps) is False
    assert phone.log == [TAP_STATUS]


@pytest.mark.parametrize("number", [0, 2], ids=["tap", "back"])
def test_an_input_without_effect_is_not_repeated(nav, number):
    step = generated_steps(nav)[number]
    step.retry_on_failure, step.max_retries = True, 3
    phone = Phone([HOME, None, DETAIL_PAGE][number])
    assert run(nav, phone, [step]) is False
    assert len(phone.log) == 1


def test_nothing_runs_when_its_screens_are_forgotten(nav):
    steps = generated_steps(nav)
    nav.get_graph(PKG).screens.clear()
    phone = Phone(HOME)
    assert run(nav, phone, steps) is False
    assert phone.log == []


def test_a_failed_learned_step_ends_the_flow(nav):
    tap, _, back = generated_steps(nav)
    assert strict_tap.contains_strict_tap([tap])
    assert strict_tap.contains_strict_tap([back])
    assert not strict_tap.contains_strict_tap([FlowStep(step_type="go_back")])


@pytest.mark.parametrize(
    "fields",
    [
        dict(step_type="go_back", target_screen_id="b"),
        dict(
            step_type="tap",
            x=1,
            y=1,
            target_screen_id="b",
            expected_screen_id="a",
            screen_package=PKG,
        ),
    ],
    ids=["no source", "not strict"],
)
def test_incomplete_learned_steps_are_refused(fields):
    with pytest.raises(ValueError):
        FlowStep(**fields)


def run_flow(nav, phone, steps):
    """The whole flow, as the scheduler runs it."""
    ex = executor(nav, phone)
    ex.flow_manager = ex.execution_history = Mock()
    ex.performance_monitor = None
    ex._variable_context = {}
    ex._navigate_to_expected_screen = AsyncMock(return_value=False)
    ex.step_handlers = {
        "tap": ex._execute_tap,
        "go_back": ex._execute_go_back,
        "launch_app": ex._execute_launch_app,
    }
    flow = SensorCollectionFlow(
        flow_id="flow",
        device_id="phone",
        name="Flow",
        steps=steps,
        stop_on_error=False,
        auto_wake_before=False,
        auto_sleep_after=False,
        start_from_current_screen=True,
    )
    return asyncio.run(ex.execute_flow(flow, force_execute=True))


def test_a_flow_stops_at_a_failed_learned_step(nav):
    steps = generated_steps(nav)
    later = FlowStep(step_type="tap", x=1, y=1)
    phone = Phone(HOME, {TAP_STATUS: CLIMATE_TAB})
    result = run_flow(nav, phone, [*steps, later])
    assert result.success is False
    assert phone.log == [TAP_STATUS]


def test_the_app_restarts_if_a_launch_could_leave_it_on_another_tab(nav):
    learn(nav, HOME, STATUS_PAGE, element_text="Status")
    set_home(nav, HOME)
    assert generate(nav)["flow"]["steps"][0]["step_type"] == "launch_app"
    learn(nav, HOME, CLIMATE_TAB, element_text="Status", x=5, y=5)
    assert generate(nav)["flow"]["steps"][0]["step_type"] == "restart_app"


# ---------- something on top ----------


def locate(elements, spec):
    phone = Phone((MAIN, elements))
    return asyncio.run(strict_tap.locate(phone, "device", spec))


def test_no_strict_tap_on_an_element_under_a_button():
    row = box(0, 1800, 1000, 200, True, text="Status")
    bar = box(0, 1850, 1000, 150, True, text="Start climate")
    with pytest.raises(strict_tap.StrictTapError, match="something else"):
        locate([row, bar], {"text": "Status"})


def test_no_strict_tap_on_a_card_with_a_button_in_its_centre():
    card = box(0, 0, 1000, 400, True, desc="Klimatisierung")
    button = box(400, 150, 200, 100, True, desc="Klimatisierung starten")
    with pytest.raises(strict_tap.StrictTapError, match="something else"):
        locate([card, button], {"content_desc": "Klimatisierung"})


def test_strict_tap_on_a_card_with_a_button_beside_its_centre():
    card = box(0, 0, 1000, 400, True, desc="Klimatisierung")
    button = box(800, 150, 150, 100, True, desc="Klimatisierung starten")
    assert locate([card, button], {"content_desc": "Klimatisierung"}) == (500, 200)


def test_strict_tap_on_a_label_inside_a_button():
    assert locate([SCREEN, ROW, ROW_LABEL], {"text": "Status"}) == (120, 140)


# ---------- naming the tapped element ----------


def box(x, y, width, height, clickable=False, **fields):
    element = el(**fields)
    element["bounds"] = {"x": x, "y": y, "width": width, "height": height}
    element["clickable"] = True  # Inherited, so not to be trusted
    element["clickable_self"] = clickable
    return element


ROW = box(0, 100, 1000, 100, True)
ROW_LABEL = box(20, 120, 200, 40, text="Status")
ROW_VALUE = box(800, 120, 150, 40, text="312 km")
SCREEN = box(0, 0, 1000, 2000)


def test_a_label_inside_the_button_names_it():
    screen = [box(0, 0, 1000, 2000, rid="root"), ROW, ROW_VALUE, ROW_LABEL]
    # Tapped on the value, but the label does not change
    assert tapped_element.find(screen, 850, 140)["text"] == "Status"


@pytest.mark.parametrize(
    "screen, point",
    [
        ([box(0, 0, 1000, 2000, rid="root", text="Car")], (5, 5)),
        ([box(0, 0, 1000, 2000, rid="root"), box(0, 0, 90, 90, True)], (5, 5)),
        ([SCREEN, ROW, ROW_LABEL, box(0, 500, 100, 100, text="Status")], (50, 140)),
        ([SCREEN, ROW, ROW_LABEL, box(10, 110, 300, 60, True)], (900, 140)),
        ([SCREEN, ROW, ROW_LABEL], (50, 900)),
        ([], (5, 5)),
        ([SCREEN, ROW, ROW_LABEL], (None, None)),
    ],
    ids=[
        "no button",
        "button without a name",
        "same label twice",
        "label belongs to another button",
        "beside it",
        "no elements",
        "no position",
    ],
)
def test_no_element_when_in_doubt(screen, point):
    assert tapped_element.find(screen, *point) is None


def test_a_large_picture_is_not_named():
    # Its centre can do something else than the corner that was tapped
    root = box(0, 0, 1000, 2000, rid="root")
    car = box(0, 200, 1000, 1200, True, rid="car_view")
    label = box(400, 700, 200, 60, text="Doors")
    assert tapped_element.find([root, car, label], 60, 250) is None
    assert tapped_element.find([root, car, label], 450, 720)["text"] == "Doors"


def test_the_button_on_top_is_the_one_pressed():
    below = box(0, 0, 100, 100, True, text="Start")
    dialog = box(0, 0, 500, 200, True, text="Cancel")
    assert tapped_element.find([SCREEN, below, dialog], 50, 50)["text"] == "Cancel"


def test_a_taught_tap_can_be_used_in_a_smart_flow(nav):
    home = (MAIN, [SCREEN, title("Car"), box(100, 400, 100, 50, True, text="Status")])
    learn(nav, home, STATUS_PAGE, x=110, y=410)
    set_home(nav, home)
    (tap,) = inputs(generate(nav)["flow"])
    assert tap["element"]["text"] == "Status"
