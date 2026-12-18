"""break_loop / continue_loop inside a conditional must reach the loop (issue #28).

Runs the real loop, conditional and swipe handlers against a mocked ADB bridge.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture
def flows(monkeypatch):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    # Load the real executor and models in an isolated package (see test_capture_empty_values).
    package = ModuleType("_loop_signal_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        yield SimpleNamespace(
            executor=importlib.import_module(f"{package.__name__}.flow_executor"),
            models=importlib.import_module(f"{package.__name__}.flow_models"),
        )


def make_executor(flows, ui_text="Ready"):
    executor = object.__new__(flows.executor.FlowExecutor)
    executor._variable_context = {}
    executor.adb_bridge = SimpleNamespace(
        get_ui_elements=AsyncMock(return_value=[{"text": ui_text}]),
        swipe=AsyncMock(),
    )
    t = flows.models.FlowStepType
    executor.step_handlers = {
        t.LOOP: executor._execute_loop,
        t.CONDITIONAL: executor._execute_conditional,
        t.BREAK_LOOP: executor._execute_break_loop,
        t.CONTINUE_LOOP: executor._execute_continue_loop,
        t.SWIPE: executor._execute_swipe,
    }
    return executor


def step(flows, step_type, **kwargs):
    return flows.models.FlowStep(step_type=step_type, **kwargs)


def swipe(flows):
    return step(
        flows, "swipe", start_x=500, start_y=1500, end_x=500, end_y=500, duration=1
    )


def conditional(flows, true_steps=None, false_steps=None):
    return step(
        flows,
        "conditional",
        condition="element_exists:text=Ready",
        true_steps=true_steps,
        false_steps=false_steps,
    )


def loop(flows, body, iterations=3):
    return step(flows, "loop", iterations=iterations, loop_steps=body)


def run(flows, executor, top):
    result = flows.models.FlowExecutionResult(
        flow_id="flow", success=True, executed_steps=0, execution_time_ms=0
    )
    ok = asyncio.run(executor._execute_single_step("device", top, result))
    return ok


def counts(executor):
    return (
        executor.adb_bridge.get_ui_elements.await_count,
        executor.adb_bridge.swipe.await_count,
    )


def test_break_in_true_branch_stops_loop(flows):
    ex = make_executor(flows)
    body = [conditional(flows, true_steps=[step(flows, "break_loop"), swipe(flows)]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (1, 0)


def test_continue_in_true_branch_skips_rest_of_iteration(flows):
    ex = make_executor(flows)
    body = [conditional(flows, true_steps=[step(flows, "continue_loop"), swipe(flows)]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (3, 0)


def test_break_in_false_branch_stops_loop(flows):
    ex = make_executor(flows, ui_text="Loading")
    body = [conditional(flows, false_steps=[step(flows, "break_loop"), swipe(flows)]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (1, 0)


def test_continue_in_false_branch_skips_rest_of_iteration(flows):
    ex = make_executor(flows, ui_text="Loading")
    body = [conditional(flows, false_steps=[step(flows, "continue_loop"), swipe(flows)]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (3, 0)


def test_branch_not_taken_runs_body(flows):
    # Target not visible: no break, both swipes run every iteration.
    ex = make_executor(flows, ui_text="Loading")
    body = [conditional(flows, true_steps=[step(flows, "break_loop")]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (3, 3)


def test_scroll_until_visible(flows):
    # The #27 use case: swipe until the card is on screen, then stop.
    ex = make_executor(flows)
    ex.adb_bridge.get_ui_elements = AsyncMock(
        side_effect=[[{"text": "Loading"}], [{"text": "Loading"}], [{"text": "Ready"}]]
    )
    body = [conditional(flows, true_steps=[step(flows, "break_loop")]), swipe(flows)]
    assert run(flows, ex, loop(flows, body, iterations=5)) is True
    assert counts(ex) == (3, 2)


def test_break_in_nested_conditional_reaches_loop(flows):
    ex = make_executor(flows)
    inner = conditional(flows, true_steps=[step(flows, "break_loop")])
    body = [conditional(flows, true_steps=[inner, swipe(flows)]), swipe(flows)]
    assert run(flows, ex, loop(flows, body)) is True
    assert counts(ex) == (2, 0)


def test_inner_break_only_stops_inner_loop(flows):
    ex = make_executor(flows)
    inner = loop(flows, [conditional(flows, true_steps=[step(flows, "break_loop")]), swipe(flows)])
    outer = loop(flows, [inner, swipe(flows)], iterations=2)
    assert run(flows, ex, outer) is True
    # Each outer iteration: one check, inner breaks, then the outer swipe.
    assert counts(ex) == (2, 2)


def test_break_outside_loop_propagates_to_flow_runner(flows):
    # No enclosing loop: the signal reaches the top-level step runner, which
    # records it as a failed step. Later steps in the branch must not run.
    ex = make_executor(flows)
    top = conditional(flows, true_steps=[step(flows, "break_loop"), swipe(flows)])
    with pytest.raises(flows.executor.LoopBreakException):
        run(flows, ex, top)
    assert counts(ex) == (1, 0)
