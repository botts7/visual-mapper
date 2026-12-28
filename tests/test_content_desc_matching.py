"""content_desc matching and strict taps (issue #27).

The reporter's case: "Klimatisierung" (opens a page) sits next to
"Klimatisierung starten" (starts the climate control). Tapping the wrong one
has a real effect on the car.
"""

import asyncio
import importlib
import io
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from PIL import Image

START = "Klimatisierung starten"
PAGE = "Klimatisierung"


def node(path, text="", desc="", bounds=(0, 0, 10, 10), **extra):
    parts = path.split("/")
    x, y, w, h = bounds
    return {
        "text": text,
        "content_desc": desc,
        "class": extra.pop("cls", "android.widget.Button"),
        "resource_id": extra.pop("resource_id", ""),
        "bounds": {"x": x, "y": y, "width": w, "height": h},
        "enabled": True,
        "path": path,
        "parent_path": "/".join(parts[:-1]) or None,
        "sibling_index": int(parts[-1]),
        **extra,
    }


def climate(start=(100, 500, 200, 100), page=(100, 300, 200, 100)):
    return [
        node("0", cls="android.widget.FrameLayout"),
        node("0/0", desc=PAGE, bounds=page),
        node("0/1", desc=START, bounds=start),
        node("0/2", desc="Zieltemperatur 21,5 °C", cls="android.view.View"),
    ]


PAGE_ONLY = climate()[:2]


@pytest.fixture(scope="module")
def vm():
    backend = Path(__file__).resolve().parents[1] / "backend"
    package = ModuleType("_content_desc_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with pytest.MonkeyPatch.context() as mp, patch.dict(
        sys.modules, {package.__name__: package}
    ):
        mp.syspath_prepend(str(backend))
        load = importlib.import_module
        yield SimpleNamespace(
            executor=load(f"{package.__name__}.flow_executor"),
            models=load(f"{package.__name__}.flow_models"),
            scheduler=load(f"{package.__name__}.flow_scheduler"),
            sensors=load("core.sensors.sensor_models"),
            updater=load("core.sensors.sensor_updater"),
            extractor=load("core.sensors.text_extractor"),
            finder=load("utils.element_finder"),
            service=load("services.flow_service"),
        )


def new_result(vm, **kw):
    return vm.models.FlowExecutionResult(
        flow_id="f", success=True, executed_steps=0, execution_time_ms=0, **kw
    )


def new_executor(vm, *dumps, activity="com.app/.Main"):
    """Each dump is served once; the last one repeats. An exception is raised."""
    queue = list(dumps)

    async def get_ui(_device, **_kw):
        ui = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(ui, Exception):
            raise ui
        return ui

    ex = object.__new__(vm.executor.FlowExecutor)
    ex.adb_bridge = SimpleNamespace(
        get_ui_elements=AsyncMock(side_effect=get_ui),
        tap=AsyncMock(),
        get_current_activity=AsyncMock(return_value=activity),
    )
    ex.element_finder = vm.finder.SmartElementFinder()
    ex._variable_context = {}
    ex.step_handlers = {
        "tap": ex._execute_tap,
        "conditional": ex._execute_conditional,
        "loop": ex._execute_loop,
    }
    return ex


def tap_step(vm, element, **kw):
    return vm.models.FlowStep(step_type="tap", element=element, **kw)


def strict(vm, element=None, **kw):
    return tap_step(vm, element or {"content_desc": START}, strict=True, **kw)


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("asyncio.sleep", AsyncMock()):
        yield


def run(vm, ex, step, result=None):
    result = result or new_result(vm)
    ok = asyncio.run(ex._execute_step_with_retry("d", step, result))
    return ok, result


def taps(ex):
    return [c.args[1:] for c in ex.adb_bridge.tap.await_args_list]


# ---------- conditions ----------


@pytest.mark.parametrize(
    "criteria,ui,expected",
    [
        (f"content-desc={START}", climate(), True),
        (f"content-desc={START}", PAGE_ONLY, False),
        (f"content-desc={PAGE}", climate()[2:], False),  # exact, not a prefix
        (r"content-desc~=Zieltemperatur [\d,]+ °C", climate(), True),
        (r"content-desc~=Klima", climate(), False),  # whole description
        ("content-desc=a=b", [node("0", desc="a=b")], True),
        # Seen on a real phone: one description over several lines
        (r"content-desc~=\d+%, .*", [node("0", desc="87%, Switched off\n475\nkm")], True),
    ],
)
def test_condition(vm, criteria, ui, expected):
    ex = new_executor(vm, ui)
    got = asyncio.run(ex._evaluate_condition("d", f"element_exists:{criteria}"))
    assert got is expected
    # A cached fast dump has no content_desc at all
    assert ex.adb_bridge.get_ui_elements.await_args.kwargs.get("force_refresh") is True


def test_text_condition_unchanged(vm):
    ex = new_executor(vm, [node("0", text="Laden")])
    assert asyncio.run(ex._evaluate_condition("d", "element_exists:text=Laden"))
    assert not ex.adb_bridge.get_ui_elements.await_args.kwargs


# ---------- validate_screen ----------


@pytest.mark.parametrize(
    "spec,ui,expected",
    [
        ({"content_desc": START}, climate(), True),
        ({"content-desc": START}, PAGE_ONLY, False),
        ({"content_desc_pattern": "Klimatisierung.*"}, PAGE_ONLY, True),
        ({"content_desc_pattern": "starten"}, climate(), False),
        ({"content_desc": START, "class": "android.view.View"}, climate(), False),
    ],
)
def test_validate_screen(vm, spec, ui, expected):
    ex = new_executor(vm, ui)
    step = vm.models.FlowStep(step_type="validate_screen", validation_element=spec)
    assert asyncio.run(ex._execute_validate_screen("d", step, new_result(vm))) is expected


# ---------- normal taps ----------


def test_normal_tap_follows_content_desc_when_it_moved(vm):
    ex = new_executor(vm, climate(start=(100, 900, 200, 100)))
    old = {"x": 100, "y": 500, "width": 200, "height": 100}
    ok, _ = run(vm, ex, tap_step(vm, {"content_desc": START, "bounds": old}, x=200, y=550))
    assert ok and taps(ex) == [(200, 950)]


def test_normal_tap_by_pattern(vm):
    ex = new_executor(vm, climate())
    ok, _ = run(vm, ex, tap_step(vm, {"content_desc_pattern": ".* starten"}, x=1, y=1))
    assert ok and taps(ex) == [(200, 550)]


def test_normal_tap_keeps_the_coordinate_fallback(vm):
    ex = new_executor(vm, PAGE_ONLY)
    ok, _ = run(vm, ex, tap_step(vm, {"content_desc": START}, x=7, y=8))
    assert ok and taps(ex) == [(7, 8)]


# ---------- strict taps ----------


def test_strict_tap_hits_only_the_exact_button(vm):
    ex = new_executor(vm, climate())
    ok, _ = run(vm, ex, strict(vm))
    assert ok and taps(ex) == [(200, 550)]
    calls = ex.adb_bridge.get_ui_elements.await_args_list
    assert len(calls) == 2  # found, then checked again
    assert all(c.kwargs.get("force_refresh") is True for c in calls)


STORED = {"x": 100, "y": 500, "width": 200, "height": 100}


@pytest.mark.parametrize(
    "dumps,reason",
    [
        ([PAGE_ONLY], "not found"),
        ([[]], "not found"),
        ([climate() + [node("0/9", desc=START, bounds=(0, 900, 9, 9))]], "2 elements"),
        ([climate(), PAGE_ONLY], "not found"),  # gone at the recheck
        ([climate(start=(0, 0, 0, 0))], "no usable position"),
        ([[node("0", desc=START, enabled=False)]], "disabled"),
        ([ValueError("dump failed")], "dump failed"),
        ([climate(), ValueError("dump failed")], "dump failed"),
    ],
)
def test_strict_tap_never_falls_back(vm, dumps, reason):
    ex = new_executor(vm, *dumps)
    step = strict(
        vm,
        {"content_desc": START, "path": "0/0", "bounds": STORED},
        x=200,
        y=550,
    )
    ok, result = run(vm, ex, step)
    assert ok is False and taps(ex) == []
    assert reason in result.error_message


def test_strict_tap_waits_for_a_moving_button(vm):
    moved = climate(start=(100, 700, 200, 100))
    ex = new_executor(vm, climate(), moved, moved)
    ok, _ = run(vm, ex, strict(vm))
    assert ok and taps(ex) == [(200, 750)]


def test_strict_tap_gives_up_when_it_keeps_moving(vm):
    ex = new_executor(vm, *[climate(start=(0, y, 10, 10)) for y in range(0, 900, 100)])
    ok, result = run(vm, ex, strict(vm))
    assert ok is False and taps(ex) == [] and "moving" in result.error_message


def test_every_given_field_must_match(vm):
    ui = climate() + [node("0/9", desc=START, cls="android.view.View", bounds=(0, 0, 4, 4))]
    ex = new_executor(vm, ui)
    ok, _ = run(vm, ex, strict(vm, {"content_desc": START, "class": "android.view.View"}))
    assert ok and taps(ex) == [(2, 2)]


def test_strict_pattern_matching_two_buttons_is_refused(vm):
    ex = new_executor(vm, climate())
    ok, _ = run(vm, ex, strict(vm, {"content_desc_pattern": "Klimatisierung.*"}))
    assert ok is False and taps(ex) == []


def test_strict_tap_is_not_repeated_when_the_screen_does_not_change(vm):
    for strict_mode in (False, True):
        ex = new_executor(vm, climate())
        step = strict(
            vm, expected_activity="com.app/.Other", retry_on_failure=True,
            validate_state=False,
        )
        result = new_result(vm, strict_mode=strict_mode)
        ok, _ = run(vm, ex, step, result)
        assert ok is (not strict_mode)
        assert len(taps(ex)) == 1
        assert result.navigation_failures


def test_strict_tap_is_not_repeated_when_the_tap_call_fails(vm):
    ex = new_executor(vm, climate())
    ex.adb_bridge.tap.side_effect = OSError("connection lost")
    ok, _ = run(vm, ex, strict(vm, retry_on_failure=True))
    assert ok is False and len(taps(ex)) == 1


def test_retry_looks_again_when_nothing_was_tapped(vm):
    ex = new_executor(vm, PAGE_ONLY, climate())
    ok, result = run(vm, ex, strict(vm, retry_on_failure=True))
    assert ok and len(taps(ex)) == 1 and result.error_message is None


@pytest.mark.parametrize("wrap", ["conditional", "loop", "nested"])
def test_failed_strict_tap_stops_the_steps_around_it(vm, wrap):
    ex = new_executor(vm, PAGE_ONLY)
    F = vm.models.FlowStep
    body = [strict(vm), F(step_type="tap", x=5, y=5)]
    cond = lambda steps: F(step_type="conditional", condition="1==1", true_steps=steps)
    step = {
        "conditional": lambda: cond(body),
        "loop": lambda: F(step_type="loop", iterations=3, loop_steps=body),
        "nested": lambda: cond([F(step_type="loop", iterations=2, loop_steps=body), body[1]]),
    }[wrap]()
    with patch.object(ex, "_evaluate_condition", AsyncMock(return_value=True)):
        ok, result = run(vm, ex, step)
    assert ok is False and taps(ex) == []
    assert "not found" in result.error_message


@pytest.mark.parametrize(
    "fields",
    [
        {"strict": True},
        {"strict": True, "element": {"class": "android.widget.Button"}},
        {"strict": True, "element": {"content_desc_pattern": "("}},
        {"element": {"content_desc_pattern": "("}},
    ],
)
def test_bad_tap_is_refused_when_saving(vm, fields):
    with pytest.raises(ValueError):
        vm.models.FlowStep(step_type="tap", x=1, y=1, **fields)


def test_bad_pattern_is_refused_when_saving(vm):
    for fields in (
        {"step_type": "conditional", "condition": "element_exists:content-desc~=("},
        {"step_type": "validate_screen", "validation_elements": [{"content_desc_pattern": "("}]},
    ):
        with pytest.raises(ValueError):
            vm.models.FlowStep(**fields)
    with pytest.raises(ValueError):
        vm.sensors.SensorSource(element_content_desc_pattern="(")


def test_strict_tap_can_be_saved_without_coordinates(vm):
    service = object.__new__(vm.service.FlowService)
    flow = lambda step: {"flow_id": "f", "device_id": "d", "steps": [step]}
    service._validate_flow_data(
        flow({"step_type": "tap", "strict": True, "element": {"content_desc": START}})
    )
    with pytest.raises(Exception):
        service._validate_flow_data(
            flow({"step_type": "tap", "element": {"content_desc": START}})
        )


# ---------- whole flow, and who runs it ----------


def new_flow(vm, steps, **kw):
    return vm.models.SensorCollectionFlow(
        flow_id="f", device_id="d", name="n", steps=steps, **kw
    )


@pytest.mark.parametrize("is_strict,expected", [(True, []), (False, [(9, 9), (5, 5)])])
def test_flow_stops_after_a_failed_strict_tap(vm, is_strict, expected):
    """Also with stop_on_error off, which is the default."""
    ex = new_executor(vm, PAGE_ONLY)
    ex.flow_manager = Mock()
    ex.sensor_manager = Mock(get_sensor=Mock(return_value=None))
    ex.execution_history = Mock()
    ex.navigation_manager = None
    ex.performance_monitor = None
    ex.adb_bridge.ensure_screen_on = AsyncMock(return_value=True)
    ex._ensure_known_starting_point = AsyncMock(return_value=True)
    ex._reset_app_state = AsyncMock()
    F = vm.models.FlowStep
    first = strict(vm, x=9, y=9) if is_strict else F(step_type="tap", x=9, y=9)
    flow = new_flow(vm, [first, F(step_type="tap", x=5, y=5)])
    assert flow.stop_on_error is False
    result = asyncio.run(ex.execute_flow(flow))
    assert taps(ex) == expected, result.error_message
    assert result.success is (not is_strict)
    if is_strict:
        assert result.failed_step == 0 and "not found" in result.error_message


@pytest.mark.parametrize("method", ["android", "auto"])
def test_strict_flow_never_goes_to_the_companion_app(vm, method):
    F = vm.models.FlowStep
    nested = F(step_type="conditional", condition="a==b", false_steps=[strict(vm)])
    router = object.__new__(vm.scheduler.ExecutionRouter)
    for name in ("_execute_on_server", "_execute_on_android", "_execute_auto"):
        setattr(router, name, AsyncMock(return_value=name))
    flow = new_flow(vm, [nested], execution_method=method)
    assert asyncio.run(router.execute_flow(flow)) == "_execute_on_server"
    plain = new_flow(vm, [F(step_type="tap", x=1, y=1)], execution_method=method)
    assert asyncio.run(router.execute_flow(plain)) != "_execute_on_server"

    service = object.__new__(vm.service.FlowService)
    assert service._resolve_execution_method(flow, "android") == "server"
    assert service._resolve_execution_method(plain, "android") == "android"


# ---------- capture ----------


def png_bytes():
    out = io.BytesIO()
    Image.new("RGB", (4, 4)).save(out, "PNG")
    return out.getvalue()


def desc_sensor(vm, **source):
    m = vm.sensors
    return m.SensorDefinition(
        sensor_id="t",
        device_id="d",
        friendly_name="t",
        source=m.SensorSource(
            # Recorded with the sensor, must not be used as a fallback
            custom_bounds={"x": 0, "y": 0, "width": 10, "height": 10},
            element_class="android.widget.Button",
            **source,
        ),
        extraction_rule=m.TextExtractionRule(method="exact"),
    )


TEMPERATURE = {"element_content_desc_pattern": r"Zieltemperatur [\d,]+ °C"}


def capture(vm, sensor, ui):
    ex = new_executor(vm, ui)
    ex._session_captured_sensors = {}
    ex.adb_bridge.capture_screenshot = AsyncMock(return_value=png_bytes())
    ex.adb_bridge.devices = {}
    ex.sensor_manager = SimpleNamespace(
        get_sensor=lambda _d, _s: sensor, update_sensor=Mock()
    )
    ex.text_extractor = vm.extractor.TextExtractor()
    ex.mqtt_manager = SimpleNamespace(
        publish_discovery=AsyncMock(),
        publish_state_batch=AsyncMock(return_value={"success": 1, "failed": 0}),
    )
    step = SimpleNamespace(sensor_ids=["t"], screen_package=None, screen_activity=None)
    result = new_result(vm)
    asyncio.run(ex._execute_capture_sensors("d", step, result))
    assert ex.adb_bridge.get_ui_elements.await_args.kwargs["force_refresh"] is True
    return dict(result.captured_sensors)


def test_capture_reads_the_description(vm):
    got = capture(vm, desc_sensor(vm, **TEMPERATURE), climate())
    assert got == {"t": "Zieltemperatur 21,5 °C"}


def test_capture_exact_description_prefers_the_text(vm):
    ui = [node("0", text="21,5", desc="Zieltemperatur")]
    assert capture(vm, desc_sensor(vm, element_content_desc="Zieltemperatur"), ui) == {"t": "21,5"}


@pytest.mark.parametrize("extra", [[], climate()[3:] * 2])
def test_capture_missing_or_ambiguous_gives_no_value(vm, extra):
    assert capture(vm, desc_sensor(vm, **TEMPERATURE), PAGE_ONLY + extra) == {}


def test_background_update_reads_the_description(vm):
    up = object.__new__(vm.updater.SensorUpdater)
    up.text_extractor = Mock(extract_outcome=Mock(return_value=("", False)))
    up.sensor_manager = Mock()
    up.mqtt_manager = AsyncMock()
    asyncio.run(up._update_sensor(desc_sensor(vm, **TEMPERATURE), b"", climate()))
    assert up.text_extractor.extract_outcome.call_args.args[0] == "Zieltemperatur 21,5 °C"


# ---------- nothing around a strict tap may undo it ----------


@pytest.mark.parametrize("wrapper", ["conditional", "loop"])
def test_retried_wrapper_does_not_send_a_strict_tap_again(vm, wrapper):
    F = vm.models.FlowStep
    ex = new_executor(vm, climate())
    ex._evaluate_condition = AsyncMock(return_value=True)
    ex.step_handlers["validate_screen"] = AsyncMock(return_value=False)
    body = [strict(vm), F(step_type="validate_screen")]
    fields = {"true_steps": body, "condition": "x"} if wrapper == "conditional" else {"loop_steps": body}
    ok, _ = run(vm, ex, F(step_type=wrapper, retry_on_failure=True, **fields))
    assert ok is False and len(taps(ex)) == 1


def test_retry_after_an_earlier_strict_tap_still_works(vm):
    ex = new_executor(vm, climate())
    result = new_result(vm)
    run(vm, ex, strict(vm), result)
    ex.step_handlers["wait"] = AsyncMock(side_effect=[False, True])
    ok, _ = run(vm, ex, vm.models.FlowStep(step_type="wait", retry_on_failure=True), result)
    assert ok is True


@pytest.mark.parametrize("is_strict", [True, False])
def test_flow_with_a_strict_tap_skips_no_steps(vm, is_strict):
    F = vm.models.FlowStep
    ex = new_executor(vm, climate())
    ex.sensor_manager = Mock()
    ex._sensor_needs_update = Mock(return_value=(False, 300))
    tap = strict(vm) if is_strict else F(step_type="tap", x=1, y=1)
    flow = new_flow(vm, [F(step_type="tap", x=1, y=1), tap, F(step_type="capture_sensors", sensor_ids=["t"])])
    assert ex._analyze_skippable_steps(flow) == (set() if is_strict else {0, 1, 2})


def test_several_matches_keep_the_recorded_position(vm):
    """Flows recorded before #27 hold content_desc and x/y, but no bounds."""
    ui = [node(f"0/{i}", desc="More", bounds=(100 * i, 0, 10, 10)) for i in range(3)]
    ex = new_executor(vm, ui)
    ok, _ = run(vm, ex, tap_step(vm, {"content_desc": "More"}, x=205, y=5))
    assert ok and taps(ex) == [(205, 5)]


def test_pattern_tap_uses_a_full_dump(vm):
    ex = new_executor(vm, climate())
    run(vm, ex, tap_step(vm, {"content_desc_pattern": ".* starten"}, x=1, y=1))
    assert ex.adb_bridge.get_ui_elements.await_args.kwargs["force_refresh"] is True


@pytest.mark.parametrize("is_strict", [True, False])
def test_strict_flow_is_not_consolidated(vm, is_strict):
    s = object.__new__(vm.scheduler.FlowScheduler)
    s._queues = {"d": asyncio.PriorityQueue()}
    s._device_locks, s._queue_depths = {}, {}
    s._queued_flow_ids = {"d": set()}
    s._scheduler_tasks = {"d": Mock(done=Mock(return_value=False))}
    s._consolidation_enabled = True
    s._try_consolidation = Mock(return_value=(False, None))
    s._log_activity = Mock()
    step = strict(vm) if is_strict else vm.models.FlowStep(step_type="tap", x=1, y=1)
    asyncio.run(s.schedule_flow(new_flow(vm, [step])))
    assert s._try_consolidation.called is (not is_strict)


def test_strict_step_in_an_action(vm):
    module = importlib.import_module("utils.action_executor")
    step = {"step_type": "tap", "strict": True, "x": 9, "y": 9, "element": {"content_desc": START}}
    for ui, expected in ((climate(), [(200, 550)]), (PAGE_ONLY, [])):
        ex = new_executor(vm, ui)
        actions = object.__new__(module.ActionExecutor)
        actions.adb_bridge = ex.adb_bridge
        try:
            asyncio.run(actions._execute_navigation_step("d", step))
        except Exception as e:
            assert "not found" in str(e)
        assert taps(ex) == expected


def test_strict_tap_is_not_learned_as_coordinates(vm):
    # Its top-level imports only resolve inside the ML container
    stubs = {
        "navigation_models": Mock(TransitionAction=dict),
        "navigation_manager": Mock(),
    }
    with patch.dict(sys.modules, stubs):
        miner = importlib.import_module("ml_components.navigation_miner")
    m = object.__new__(miner.NavigationMiner)
    assert m._extract_action_from_step(strict(vm, x=1, y=2)) is None
    plain = vm.models.FlowStep(step_type="tap", x=1, y=2)
    assert m._extract_action_from_step(plain)["x"] == 1
