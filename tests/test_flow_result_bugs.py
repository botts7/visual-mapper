"""Failed steps, resource-id conditions and forced sensor captures.

Runs the real FlowExecutor against a mocked ADB bridge.
"""

import asyncio
import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

OK_ID = "com.example.car:id/btn_ok"
TAP = {"step_type": "tap", "x": 10, "y": 20}
BAD_CHECK = {"step_type": "validate_screen", "validation_element": {"text": "Missing"}}


@pytest.fixture
def flows(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Load the real modules in an isolated package (see test_loop_signals).
    package = ModuleType("_flow_result_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    main = ModuleType("main")
    main.wizard_active_devices = set()
    with patch.dict(sys.modules, {package.__name__: package, "main": main}):
        yield SimpleNamespace(
            **{
                name: importlib.import_module(f"{package.__name__}.flow_{name}")
                for name in ("executor", "models", "scheduler")
            }
        )


def make_executor(flows):
    executor = object.__new__(flows.executor.FlowExecutor)
    executor.adb_bridge = Mock(
        tap=AsyncMock(),
        sleep_screen=AsyncMock(),
        get_connected_devices=AsyncMock(return_value=[]),
        get_current_activity=AsyncMock(return_value="app/.Main"),
        # Same keys as ADBBridge.get_ui_elements returns
        get_ui_elements=AsyncMock(return_value=[{"text": "OK", "resource_id": OK_ID}]),
        capture_screenshot=AsyncMock(return_value=b""),
    )
    executor.flow_manager = Mock()
    executor.execution_history = Mock()
    executor.performance_monitor = None
    executor._variable_context = {}
    executor.step_handlers = {
        "tap": executor._execute_tap,
        "validate_screen": executor._execute_validate_screen,
        "conditional": executor._execute_conditional,
        "capture_sensors": executor._execute_capture_sensors,
    }
    return executor


def run(flows, executor, steps, force=False, **options):
    flow = flows.models.SensorCollectionFlow(
        flow_id="flow",
        device_id="phone",
        name="Flow",
        steps=[flows.models.FlowStep(**step) for step in steps],
        auto_wake_before=False,
        start_from_current_screen=True,
        **{"auto_sleep_after": False, **options},
    )
    with patch("asyncio.sleep", AsyncMock()):
        result = asyncio.run(executor.execute_flow(flow, force_execute=force))
    return result, flow


# --- a failed step is not a success -----------------------------------------


@pytest.mark.parametrize("steps", [[BAD_CHECK, TAP], [TAP, BAD_CHECK]])
def test_failed_step_fails_the_flow_but_the_rest_still_runs(flows, steps):
    executor = make_executor(flows)
    result, flow = run(flows, executor, steps)
    executor.adb_bridge.tap.assert_awaited_once()
    assert result.success is False
    assert result.partial_success is True
    assert result.failed_step == steps.index(BAD_CHECK)
    assert flow.last_success is False and flow.last_error
    assert (flow.success_count, flow.failure_count) == (0, 1)


def test_first_failure_is_the_one_reported(flows):
    result, _ = run(flows, make_executor(flows), [BAD_CHECK, TAP, BAD_CHECK])
    assert result.failed_step == 0
    assert "Step 1" in result.error_message


def test_stopped_flow_is_not_partial(flows):
    result, _ = run(
        flows, make_executor(flows), [BAD_CHECK, TAP], stop_on_error=True
    )
    assert (result.success, result.partial_success) == (False, False)


def test_good_flow_is_a_success(flows):
    result, flow = run(flows, make_executor(flows), [TAP])
    assert (result.success, result.partial_success) == (True, False)
    assert flow.last_success is True


@pytest.mark.parametrize("stop, sleeps", [(False, 1), (True, 0)])
def test_screen_still_sleeps_after_a_flow_that_ran_to_the_end(flows, stop, sleeps):
    executor = make_executor(flows)
    run(flows, executor, [BAD_CHECK, TAP], auto_sleep_after=True, stop_on_error=stop)
    assert executor.adb_bridge.sleep_screen.await_count == sleeps


@pytest.mark.parametrize("partial, android_runs", [(True, 0), (False, 1)])
def test_partial_flow_is_not_run_again_by_the_fallback(flows, partial, android_runs):
    module = flows.scheduler
    router = object.__new__(module.ExecutionRouter)
    router.is_android_capable = Mock(return_value=True)
    server = SimpleNamespace(success=False, partial_success=partial)
    router._execute_on_server = AsyncMock(return_value=server)
    router._execute_on_android = AsyncMock(
        return_value=module.ExecutionResult(success=True)
    )
    flow = SimpleNamespace(
        device_id="phone", preferred_executor="server", fallback_executor="android"
    )
    asyncio.run(router._execute_auto(flow))
    assert router._execute_on_android.await_count == android_runs


# --- element_exists:resource-id ---------------------------------------------


@pytest.mark.parametrize(
    "value, matches",
    [(OK_ID, 1), ("btn_ok", 1), ("ok", 0), ("other:id/btn_ok", 0), ("", 0)],
)
def test_resource_id_condition(flows, value, matches):
    executor = make_executor(flows)
    condition = {
        "step_type": "conditional",
        "condition": f"element_exists:resource-id={value}",
        "true_steps": [TAP],
    }
    run(flows, executor, [condition])
    assert executor.adb_bridge.tap.await_count == matches


# --- force_execute ----------------------------------------------------------


@pytest.mark.parametrize("force, captures", [(True, 1), (False, 0)])
def test_force_execute_captures_sensors_that_are_not_due(flows, force, captures):
    executor = make_executor(flows)
    executor.sensor_manager = Mock()
    models = importlib.import_module("core.sensors.sensor_models")
    executor.sensor_manager.get_sensor.return_value = models.SensorDefinition(
        sensor_id="range",
        device_id="phone",
        friendly_name="Range",
        source=models.SensorSource(element_resource_id=OK_ID),
        extraction_rule=models.TextExtractionRule(),
        last_updated=datetime.now(timezone.utc),
        update_interval_seconds=600,
    )
    step = {"step_type": "capture_sensors", "sensor_ids": ["range"], "screen_package": "app"}
    run(flows, executor, [step], force=force)
    assert executor.adb_bridge.capture_screenshot.await_count == captures
