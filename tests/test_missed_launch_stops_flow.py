"""A flow must stop when launch_app does not reach its expected screen.

Later steps would act on the wrong screen. In a car app that can press a real
control. Runs the real FlowExecutor against a mocked ADB bridge.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

APP = "com.example.car"
HOME = f"{APP}/.HomeActivity"
CLIMATE = f"{APP}/.ClimateActivity"


@pytest.fixture
def flows(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Load the real executor and models in an isolated package (see test_loop_signals).
    package = ModuleType("_missed_launch_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        yield SimpleNamespace(
            executor=importlib.import_module(f"{package.__name__}.flow_executor"),
            models=importlib.import_module(f"{package.__name__}.flow_models"),
        )


class Phone:
    """Opens `screens` in turn, one per launch, then stays on the last one."""

    def __init__(self, *screens, launches=True):
        self.screens = list(screens)
        self.current = "launcher/.Launcher"
        self.launches = launches
        self.tap = AsyncMock()
        self.stop_app = AsyncMock()

    async def launch_app(self, _device_id, _package):
        if self.launches:
            self.current = (
                self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            )
        return self.launches

    async def get_current_activity(self, _device_id):
        return self.current

    async def get_ui_elements(self, _device_id, **_kwargs):
        return []


def run(flows, phone, steps, **flow_options):
    executor = object.__new__(flows.executor.FlowExecutor)
    executor.adb_bridge = phone
    executor.flow_manager = Mock()
    executor.execution_history = Mock()
    executor.performance_monitor = None
    executor._variable_context = {}
    executor._navigate_to_expected_screen = AsyncMock(return_value=False)
    executor.step_handlers = {
        "launch_app": executor._execute_launch_app,
        "tap": executor._execute_tap,
        "conditional": executor._execute_conditional,
        "loop": executor._execute_loop,
    }
    # Same wiring as the real constructor, where it exists
    guarded = getattr(executor, "_execute_guarded_launch_app", None)
    if guarded:
        executor.step_handlers["launch_app"] = guarded
    flow = flows.models.SensorCollectionFlow(
        flow_id="flow",
        device_id="phone",
        name="Flow",
        steps=[flows.models.FlowStep(**step) for step in steps],
        auto_wake_before=False,
        auto_sleep_after=False,
        start_from_current_screen=True,
        **flow_options,
    )
    with patch("asyncio.sleep", AsyncMock()):
        return asyncio.run(executor.execute_flow(flow, force_execute=True))


def launch(**kwargs):
    return {
        "step_type": "launch_app",
        "package": APP,
        "expected_activity": CLIMATE,
        **kwargs,
    }


TAP = {"step_type": "tap", "x": 10, "y": 20}


def test_real_constructor_uses_the_guarded_launch(flows, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    executor = flows.executor.FlowExecutor(
        *[Mock() for _ in range(6)], execution_history=Mock(), navigation_manager=Mock()
    )
    assert (
        executor.step_handlers["launch_app"].__func__
        is flows.executor.FlowExecutor._execute_guarded_launch_app
    )


def test_missed_screen_stops_before_the_next_tap(flows):
    phone = Phone(HOME)
    result = run(flows, phone, [launch(), TAP])
    phone.tap.assert_not_awaited()
    assert result.success is False
    assert result.failed_step == 0
    assert "Launch failed" in result.error_message


def test_failed_launch_command_stops_before_the_next_tap(flows):
    phone = Phone(HOME, launches=False)
    result = run(flows, phone, [launch(expected_activity=None), TAP])
    phone.tap.assert_not_awaited()
    assert result.success is False
    assert result.error_message


def test_missed_screen_on_the_last_step_is_not_a_success(flows):
    result = run(flows, Phone(HOME), [launch()])
    assert result.success is False


@pytest.mark.parametrize(
    "wrapper",
    [
        lambda steps: {
            "step_type": "conditional",
            "condition": "screen_activity:Launcher",
            "true_steps": steps,
        },
        lambda steps: {"step_type": "loop", "iterations": 3, "loop_steps": steps},
    ],
    ids=["conditional", "loop"],
)
def test_missed_screen_inside_a_nested_step_stops_everything(flows, wrapper):
    phone = Phone(HOME)
    result = run(flows, phone, [wrapper([launch(), TAP]), TAP])
    phone.tap.assert_not_awaited()
    assert result.success is False
    assert result.failed_step == 0
    assert result.step_results[0].success is False


def test_launch_retry_can_still_reach_the_screen(flows):
    phone = Phone(HOME, CLIMATE)
    result = run(
        flows, phone, [launch(retry_on_failure=True, max_retries=2), TAP]
    )
    phone.tap.assert_awaited_once()
    assert result.success is True


@pytest.mark.parametrize("expected", [CLIMATE, None])
def test_good_launch_carries_on(flows, expected):
    phone = Phone(CLIMATE)
    result = run(flows, phone, [launch(expected_activity=expected), TAP])
    phone.tap.assert_awaited_once()
    assert result.success is True


@pytest.mark.parametrize(
    "output, expected",
    [
        ("** No activities found to run, monkey aborted.\n", False),
        ("Events injected: 1\n", True),
        ("", True),
    ],
)
def test_bridge_reports_an_app_that_cannot_be_opened(flows, output, expected):
    bridge_class = importlib.import_module("core.adb.adb_bridge").ADBBridge
    bridge = object.__new__(bridge_class)
    conn = SimpleNamespace(shell=AsyncMock(return_value=output))
    bridge._resolve_device_connection = AsyncMock(return_value=(conn, "phone"))
    bridge.dismiss_screensaver = AsyncMock()
    bridge._ensure_clean_ui_state = AsyncMock(return_value=True)
    with patch("asyncio.sleep", AsyncMock()):
        assert asyncio.run(bridge.launch_app("phone", APP)) is expected


def test_other_failed_steps_still_follow_stop_on_error(flows):
    phone = Phone(CLIMATE)
    run(flows, phone, [launch(), {"step_type": "tap"}, TAP], stop_on_error=False)
    phone.tap.assert_awaited_once()
