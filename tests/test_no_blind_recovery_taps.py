"""Screen recovery must never tap a guessed position.

In a car app a guessed tap can hit a real control, such as starting the climate.
Uses the real ADBBridge method names, so a call to a missing method fails here.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import pytest

PKG = "com.example.car"
MAIN = f"{PKG}/{PKG}.MainActivity"
STATUS = f"{PKG}/{PKG}.StatusActivity"
LAUNCHER = "com.launcher/.Home"


@pytest.fixture
def mods(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Load the real executor in an isolated package (see test_loop_signals).
    package = ModuleType("_blind_tap_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        executor = importlib.import_module(f"{package.__name__}.flow_executor")
        models = importlib.import_module(f"{package.__name__}.flow_models")
        bridge = importlib.import_module("core.adb.adb_bridge")
        monkeypatch.setattr(executor.asyncio, "sleep", AsyncMock())
        yield SimpleNamespace(executor=executor, models=models, bridge=bridge)


class Phone:
    """Fake device: tracks the foreground activity and records every input."""

    def __init__(self, mods, current=MAIN, on_back=None, on_start=None):
        self.current = current
        self.log = []
        self.shell_commands = []
        self.on_back = on_back
        self.on_start = on_start

        async def tap(device_id, x, y):
            self.log.append(("tap", x, y))

        async def keyevent(device_id, keycode):
            self.log.append(("key", keycode))
            if keycode == "KEYCODE_BACK" and self.on_back:
                self.current = self.on_back

        async def launch_app(device_id, package):
            self.log.append(("launch", package))
            self.current = MAIN
            return True

        async def shell(command):
            self.shell_commands.append(command)
            self.log.append(("shell", command))
            if self.on_start:
                self.current = self.on_start
                return "Starting: Intent { cmp=... }"
            return "Error: Activity class does not exist."

        conn = SimpleNamespace(shell=shell)
        cls = mods.bridge.ADBBridge
        self.bridge = create_autospec(cls, instance=True)
        self.bridge.tap.side_effect = tap
        self.bridge.keyevent.side_effect = keyevent
        self.bridge.launch_app.side_effect = launch_app
        self.bridge.get_current_activity.side_effect = lambda *a, **k: self.current
        self.bridge._resolve_device_connection.return_value = (conn, "device")
        if hasattr(cls, "start_activity"):

            async def start_activity(device_id, component):
                # Run the real method against the fake connection.
                return await cls.start_activity(self.bridge, device_id, component)

            self.bridge.start_activity.side_effect = start_activity

        # Older code asked for the screen size before tapping. Answer it, so the
        # guessed tap would show up here rather than fail on a missing method.
        self.bridge.get_screen_info = AsyncMock(
            return_value={"width": 1080, "height": 2400}
        )

    def kinds(self):
        return [entry[0] for entry in self.log]


def make_executor(mods, phone, graph=None, path=None):
    executor = object.__new__(mods.executor.FlowExecutor)
    executor.adb_bridge = phone.bridge
    executor.navigation_manager = SimpleNamespace(
        get_graph=lambda package: graph,
        find_path=lambda package, source, target: path,
    )
    return executor


def make_graph(home="main"):
    return SimpleNamespace(
        screens={
            "main": SimpleNamespace(activity=MAIN),
            "status": SimpleNamespace(activity=STATUS),
        },
        home_screen_id=home,
    )


def make_path():
    action = SimpleNamespace(action_type="tap", x=11, y=22)
    return SimpleNamespace(transitions=[SimpleNamespace(action=action)])


def navigate(executor, current=MAIN, expected=STATUS):
    return asyncio.run(
        executor._navigate_to_expected_screen("device", PKG, current, expected)
    )


def test_no_tap_without_a_learned_path(mods):
    phone = Phone(mods)
    assert navigate(make_executor(mods, phone)) is False
    assert "tap" not in phone.kinds()


def test_no_tap_at_flow_start(mods):
    phone = Phone(mods)
    ex = make_executor(mods, phone)
    asyncio.run(ex._ensure_known_starting_point("device", PKG, STATUS))
    assert "tap" not in phone.kinds()


def test_launch_step_does_not_tap_and_reports_failure(mods):
    phone = Phone(mods, current=LAUNCHER)
    ex = make_executor(mods, phone)
    step = mods.models.FlowStep(
        step_type="launch_app", package=PKG, screen_activity=STATUS
    )
    result = mods.models.FlowExecutionResult(
        flow_id="flow", success=True, executed_steps=0, execution_time_ms=0
    )
    assert asyncio.run(ex._execute_launch_app("device", step, result)) is False
    assert "Launch failed" in result.error_message
    assert "tap" not in phone.kinds()


def test_direct_launch_reaches_the_screen(mods):
    phone = Phone(mods, on_start=STATUS)
    assert navigate(make_executor(mods, phone)) is True
    assert phone.shell_commands == [f"am start -n {STATUS}"]


def test_direct_launch_adds_package_and_quotes_the_name(mods):
    phone = Phone(mods)
    navigate(make_executor(mods, phone), expected=".Status$Inner")
    assert phone.shell_commands == [f"am start -n '{PKG}/.Status$Inner'"]


def test_learned_path_runs_before_direct_launch(mods):
    phone = Phone(mods, on_start=STATUS)
    ex = make_executor(mods, phone, make_graph(), make_path())
    assert navigate(ex) is True
    # The only tap is the learned one.
    assert phone.log == [("tap", 11, 22), ("shell", f"am start -n {STATUS}")]


def test_back_reaches_home_screen_without_direct_launch(mods):
    phone = Phone(mods, current=STATUS, on_back=MAIN)
    ex = make_executor(mods, phone, make_graph())
    assert navigate(ex, current=STATUS, expected=MAIN) is True
    assert phone.log == [("key", "KEYCODE_BACK")]


def test_back_runs_before_direct_launch(mods):
    phone = Phone(mods, current=STATUS, on_start=MAIN)
    ex = make_executor(mods, phone, make_graph())
    assert navigate(ex, current=STATUS, expected=MAIN) is True
    assert phone.kinds() == ["key", "key", "key", "shell"]
