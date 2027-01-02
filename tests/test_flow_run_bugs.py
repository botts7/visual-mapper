"""Auto mode, timestamp checks, missed starts, combined flows, Samsung wake.

Runs the real flow and ADB code against a mocked phone.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

APP = "com.example.car"
TIME_ID = f"{APP}:id/updated"
TAP = {"step_type": "tap", "x": 10, "y": 20}


@pytest.fixture
def flows(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Load the real modules in an isolated package (see test_loop_signals).
    package = ModuleType("_flow_run_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        yield SimpleNamespace(
            **{
                name: importlib.import_module(f"{package.__name__}.flow_{name}")
                for name in ("executor", "models", "scheduler", "consolidation")
            }
        )


def label(text, y=100, resource_id=TIME_ID):
    """An element with the keys ADBBridge.get_ui_elements returns."""
    bounds = {"x": 50, "y": y, "width": 200, "height": 40}
    return {"text": text, "resource_id": resource_id, "class": "T", "bounds": bounds}


def make_executor(flows, **bridge):
    executor = object.__new__(flows.executor.FlowExecutor)
    defaults = {
        "get_current_activity": AsyncMock(return_value=f"{APP}/.Main"),
        "get_ui_elements": AsyncMock(return_value=[]),
        "ensure_screen_on": AsyncMock(return_value=True),
        "launch_app": AsyncMock(return_value=True),
    }
    calls = {name: AsyncMock() for name in ("tap", "swipe", "keyevent", "stop_app")}
    executor.adb_bridge = Mock(**{**defaults, **calls, **bridge})
    executor.flow_manager = Mock()
    executor.execution_history = Mock()
    executor.performance_monitor = None
    executor._variable_context = {}
    executor._session_captured_sensors = {}
    executor.step_handlers = {
        "launch_app": executor._execute_guarded_launch_app,
        "tap": executor._execute_tap,
        "validate_screen": executor._execute_validate_screen,
        "wait": executor._execute_wait,
    }
    return executor


def make_flow(flows, steps, **options):
    return flows.models.SensorCollectionFlow(
        flow_id=options.pop("flow_id", "flow"),
        device_id="phone",
        name="Flow",
        steps=[flows.models.FlowStep(**step) for step in steps],
        **{"auto_wake_before": False, "auto_sleep_after": False, **options},
    )


def execute(coroutine):
    with patch("asyncio.sleep", AsyncMock()):
        return asyncio.run(coroutine)


# --- auto mode --------------------------------------------------------------


@pytest.mark.parametrize("server_ok, method", [(True, "server"), (False, "android")])
def test_auto_mode_returns_the_result(flows, server_ok, method):
    module = flows.scheduler
    router = object.__new__(module.ExecutionRouter)
    router.is_android_capable = Mock(return_value=True)
    router._execute_on_server = AsyncMock(
        return_value=flows.models.FlowExecutionResult(
            flow_id="flow", success=server_ok, executed_steps=1, execution_time_ms=1
        )
    )
    router._execute_on_android = AsyncMock(
        return_value=module.ExecutionResult(success=True)
    )
    flow = SimpleNamespace(
        device_id="phone", preferred_executor="server", fallback_executor="android"
    )
    result = asyncio.run(router._execute_auto(flow))
    assert (result.success, result.execution_method) == (True, method)
    assert result.used_fallback is not server_ok


def test_companion_result_has_the_fields_the_scheduler_logs(flows):
    result = flows.scheduler.ExecutionResult(success=False)
    assert (result.executed_steps, result.failed_step) == (0, None)
    assert result.partial_success is False


# --- timestamp checks -------------------------------------------------------


@pytest.mark.parametrize("key", ["resource-id", "resource_id"])
def test_refresh_stops_once_the_timestamp_changes(flows, key):
    screens = [[label("10:00")], [label("10:00")], [label("10:05")]]
    executor = make_executor(flows, get_ui_elements=AsyncMock(side_effect=screens))
    step = flows.models.FlowStep(
        step_type="pull_refresh",
        validate_timestamp=True,
        timestamp_element={key: TIME_ID},
        refresh_max_retries=5,
    )
    assert execute(executor._execute_pull_refresh("phone", step, None)) is True
    assert executor.adb_bridge.swipe.await_count == 2


@pytest.mark.parametrize(
    "spec, expected",
    [
        ({"resource_id": TIME_ID}, "first"),
        ({"resource_id": TIME_ID, "bounds": {"x": 50, "y": 300}}, "second"),
        ({"resource_id": TIME_ID, "bounds": {"x": 50, "y": 900}}, "first"),
        ({"resource_id": None, "bounds": {"x": 52, "y": 502}}, "other"),
        ({"resource_id": "gone", "bounds": {"x": 50, "y": 100}}, None),
        ({"text": "first"}, None),
    ],
)
def test_timestamp_element_is_found(flows, spec, expected):
    elements = [
        {**label("no bounds", resource_id=""), "bounds": None},
        label("first"),
        label(" second ", y=300),
        label("other", y=500, resource_id=""),
    ]
    executor = make_executor(flows, get_ui_elements=AsyncMock(return_value=elements))
    text = execute(executor._extract_timestamp_text("phone", spec))
    assert text == expected
    # A cached screen would never show a change
    assert executor.adb_bridge.get_ui_elements.await_args.kwargs["force_refresh"]


@pytest.mark.parametrize("key", ["resource-id", "resource_id"])
@pytest.mark.parametrize("resource_id, valid", [(TIME_ID, True), ("other", False)])
def test_state_check_compares_resource_ids(flows, key, resource_id, valid):
    elements = AsyncMock(return_value=[label("x")])
    executor = make_executor(flows, get_ui_elements=elements)
    step = flows.models.FlowStep(
        step_type="tap", expected_ui_elements=[{"class": "T", key: resource_id}]
    )
    assert execute(executor._validate_state_hybrid("phone", step))[0] is valid


# --- a flow whose app does not open -----------------------------------------


@pytest.mark.parametrize(
    "launched, foreground, taps",
    [(True, APP, 1), (False, "launcher", 0), (False, APP, 1)],
)
def test_flow_without_launch_step_needs_its_app(flows, launched, foreground, taps):
    executor = make_executor(
        flows,
        launch_app=AsyncMock(return_value=launched),
        get_current_activity=AsyncMock(return_value=f"{foreground}/.Main"),
    )
    step = {**TAP, "screen_package": APP, "validate_state": False}
    flow = make_flow(flows, [step], stop_on_error=False)
    result = execute(executor.execute_flow(flow))
    assert executor.adb_bridge.tap.await_count == taps
    assert result.success is bool(taps)
    if not taps:
        assert result.failed_step == 0 and APP in result.error_message


# --- combined flows (Labs) --------------------------------------------------


def capture(sensor_id):
    return {"step_type": "capture_sensors", "sensor_ids": [sensor_id]}


def run_group(flows, executor, *members):
    async def fake_capture(_device_id, step, result):
        for sensor_id in step.sensor_ids:
            result.captured_sensors[sensor_id] = "42"
        return True

    executor.step_handlers["capture_sensors"] = fake_capture
    consolidator = flows.consolidation.FlowConsolidator()
    groups = consolidator.find_consolidation_opportunities(list(members))
    assert len(groups) == 1
    return execute(executor.execute_consolidated_flows(groups[0]))


LAUNCH = {"step_type": "launch_app", "package": APP}


def test_combined_flows_capture_every_sensor(flows):
    a, b = (
        make_flow(flows, [LAUNCH, capture(name)], flow_id=name) for name in ("a", "b")
    )
    executor = make_executor(flows)
    executor._session_captured_sensors = {"a": "old"}
    result = run_group(flows, executor, a, b)
    assert result.success is True, result.step_results
    assert result.captured_sensors == {"a": "42", "b": "42"}
    assert executor.adb_bridge.launch_app.await_count == 1
    assert executor._session_captured_sensors == {}
    assert a.last_success is b.last_success is True


def test_combined_flows_stop_when_the_app_does_not_open(flows):
    a, b = (
        make_flow(flows, [LAUNCH, TAP, capture(name)], flow_id=name)
        for name in ("a", "b")
    )
    executor = make_executor(flows, launch_app=AsyncMock(return_value=False))
    result = run_group(flows, executor, a, b)
    executor.adb_bridge.tap.assert_not_awaited()
    assert (result.success, result.partial_success) == (False, False)
    assert a.last_success is False and a.last_error


@pytest.mark.parametrize("stop", [True, False])
def test_combined_flows_follow_stop_on_error(flows, stop):
    check = {"step_type": "validate_screen", "validation_element": {"text": "No"}}
    a, b = (
        make_flow(
            flows, [LAUNCH, check, capture(name)], flow_id=name, stop_on_error=stop
        )
        for name in ("a", "b")
    )
    result = run_group(flows, make_executor(flows), a, b)
    assert (result.success, result.partial_success) == (False, not stop)
    assert result.failed_step == 1
    assert len(result.captured_sensors) == (0 if stop else 2)


@pytest.mark.parametrize(
    "first, second, same",
    [
        (capture("a"), capture("a"), True),
        (capture("a"), capture("b"), False),
        (TAP, {**TAP, "description": "x"}, True),
        (
            {**TAP, "element": {"class": "B"}},
            {**TAP, "x": 99, "element": {"class": "B"}},
            False,
        ),
        (
            {"step_type": "text", "text": "1"},
            {"step_type": "text", "text": "2"},
            False,
        ),
    ],
)
def test_only_equal_steps_are_shared(flows, first, second, same):
    steps = [flows.models.FlowStep(**step) for step in (first, second)]
    consolidator = flows.consolidation.FlowConsolidator()
    assert consolidator._steps_are_equivalent(steps) is same


# --- Samsung wake -----------------------------------------------------------


@pytest.mark.parametrize("wakes, power_presses", [(True, 0), (False, 1)])
def test_samsung_wake_does_not_turn_the_screen_off(flows, wakes, power_presses):
    bridge_class = importlib.import_module("core.adb.adb_bridge").ADBBridge
    bridge = object.__new__(bridge_class)
    bridge._data_dir = None
    conn = Mock(shell=AsyncMock(return_value=""))
    bridge._resolve_device_connection = AsyncMock(return_value=(conn, "phone"))
    bridge.get_samsung_screen_state = AsyncMock(side_effect=["SCREEN_OFF", "UNLOCKED"])
    bridge.is_screen_on = AsyncMock(return_value=wakes)
    unlock = bridge.unlock_screen_samsung("phone", skip_swipe_if_pin=False)
    assert execute(unlock) is True
    sent = [call.args[0] for call in conn.shell.await_args_list]
    assert sent.count("input keyevent 224") == 1
    assert sent.count("input keyevent 26") == power_presses
