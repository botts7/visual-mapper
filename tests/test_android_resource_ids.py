"""Ids like android:id/summary belong to Android, not to an app called "android".

The capture step took them for one, and stopped and opened that on every run.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.flows import flow_executor  # noqa: E402
from core.flows.flow_models import FlowExecutionResult, FlowStep  # noqa: E402


class ReachedCapture(Exception):
    """The app check is over. What follows is not tested here."""


def capture(monkeypatch, resource_id, on_screen="com.car/.Main", again=False, **step):
    """Runs the capture step up to the screenshot. Returns the calls to the phone."""
    monkeypatch.setattr(flow_executor.asyncio, "sleep", AsyncMock())
    sensor = SimpleNamespace(
        friendly_name="a",
        last_updated=None,
        update_interval_seconds=60,
        source=SimpleNamespace(element_resource_id=resource_id),
    )
    bridge = SimpleNamespace(
        get_current_activity=AsyncMock(return_value=on_screen),
        stop_app=AsyncMock(),
        launch_app=AsyncMock(return_value=False),
        capture_screenshot=AsyncMock(side_effect=ReachedCapture("here")),
        get_ui_elements=AsyncMock(side_effect=ReachedCapture("here")),
        devices={},
    )
    executor = object.__new__(flow_executor.FlowExecutor)
    executor.adb_bridge = bridge
    executor.sensor_manager = SimpleNamespace(
        get_sensor=lambda _device, _sensor: sensor, update_sensor=Mock()
    )
    executor._session_captured_sensors = {}
    result = FlowExecutionResult(
        flow_id="f", success=True, executed_steps=0, execution_time_ms=0
    )
    result.force_execute = True
    result.reading_again = again
    step = FlowStep(step_type="capture_sensors", sensor_ids=["a"], **step)
    try:
        asyncio.run(executor._execute_capture_sensors("phone", step, result))
    except ReachedCapture:
        pass
    return bridge


def reached_capture(bridge):
    return bridge.capture_screenshot.await_count + bridge.get_ui_elements.await_count


@pytest.mark.parametrize("again", [False, True])
def test_android_ids_are_not_an_app(monkeypatch, again):
    bridge = capture(monkeypatch, "android:id/summary", again=again)
    bridge.stop_app.assert_not_awaited()
    bridge.launch_app.assert_not_awaited()
    assert reached_capture(bridge)


def test_android_ids_on_another_screen_of_the_app(monkeypatch):
    bridge = capture(monkeypatch, "android:id/summary", screen_activity="com.car/.Trip")
    bridge.launch_app.assert_not_awaited()


def test_an_app_that_is_not_open_is_still_opened(monkeypatch):
    bridge = capture(monkeypatch, "com.car:id/range", on_screen="com.other/.Main")
    bridge.launch_app.assert_awaited_once_with("phone", "com.car")


def test_the_app_of_the_step_still_counts(monkeypatch):
    bridge = capture(
        monkeypatch,
        "android:id/summary",
        on_screen="com.other/.Main",
        screen_package="com.car",
    )
    bridge.launch_app.assert_awaited_once_with("phone", "com.car")


@pytest.mark.parametrize(
    "resource_id, package",
    [
        ("com.car:id/range", "com.car"),
        ("com.android.settings:id/title", "com.android.settings"),
        ("android:id/title", None),
        ("range", None),
        (":id/range", None),
        ("", None),
        (None, None),
    ],
)
def test_app_package(resource_id, package):
    from utils.resource_id import app_package

    assert app_package(resource_id) == package
