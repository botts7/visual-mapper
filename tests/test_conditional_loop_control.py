"""Exercise nested loop control with real flow steps and a simulated screen."""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest


@pytest.fixture
def flow(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Avoid loading the entire application through the flows package initializer.
    package = ModuleType("_loop_control_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        module = importlib.import_module(f"{package.__name__}.flow_executor")
        adb = AsyncMock()
        adb.get_ui_elements.return_value = [{"text": "Ready"}]
        with patch.object(module, "DeviceSecurityManager"):
            executor = module.FlowExecutor(
                adb, None, None, None, None, None,
                execution_history=Mock(), navigation_manager=Mock(),
            )
        result = module.FlowExecutionResult(
            flow_id="flow", success=False, executed_steps=0, execution_time_ms=0
        )
        yield SimpleNamespace(executor=executor, adb=adb, step=module.FlowStep, result=result)


def run_loop(flow, steps):
    loop = flow.step(step_type="loop", iterations=3, loop_steps=steps)
    return asyncio.run(flow.executor._execute_loop("device", loop, flow.result))


def swipe(flow):
    return flow.step(step_type="swipe", start_x=1, start_y=2, end_x=1, end_y=5)


@pytest.mark.parametrize("signal, checks", [("break_loop", 1), ("continue_loop", 3)])
@pytest.mark.parametrize("branch", ["true_steps", "false_steps"])
def test_conditional_skips_remaining_branch_and_loop_steps(flow, signal, checks, branch):
    label = "Ready" if branch == "true_steps" else "Missing"
    condition = flow.step(
        step_type="conditional",
        condition=f"element_exists:text={label}",
        **{branch: [flow.step(step_type=signal), swipe(flow)]},
    )
    assert run_loop(flow, [condition, swipe(flow)])
    flow.adb.swipe.assert_not_awaited()
    assert flow.adb.get_ui_elements.await_count == checks


def test_break_exits_only_innermost_loop(flow):
    condition = flow.step(
        step_type="conditional",
        condition="element_exists:text=Ready",
        true_steps=[flow.step(step_type="break_loop")],
    )
    inner = flow.step(step_type="loop", iterations=2, loop_steps=[condition])
    assert run_loop(flow, [inner, swipe(flow)])
    assert flow.adb.get_ui_elements.await_count == 3
    assert flow.adb.swipe.await_count == 3


@pytest.mark.parametrize("signal", ["break_loop", "continue_loop"])
def test_direct_loop_control(flow, signal):
    assert run_loop(flow, [flow.step(step_type=signal), swipe(flow)])
    flow.adb.swipe.assert_not_awaited()


def test_unrelated_handler_error_still_fails_step(flow):
    flow.adb.swipe.side_effect = RuntimeError("Swipe failed")
    assert not asyncio.run(flow.executor._execute_single_step("device", swipe(flow), flow.result))
