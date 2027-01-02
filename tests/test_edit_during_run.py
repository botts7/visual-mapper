"""A flow edited while it runs must keep the edit when the run ends."""

import asyncio
import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

DEVICE = "192.0.2.10:5555"


@pytest.fixture
def home(monkeypatch, tmp_path):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    package = ModuleType("_edit_during_run_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        models = importlib.import_module(f"{package.__name__}.flow_models")
        manager = importlib.import_module(f"{package.__name__}.flow_manager")
        executor = importlib.import_module(f"{package.__name__}.flow_executor")
        resolver = SimpleNamespace(sanitize_for_filename=lambda _id: "phone")
        monkeypatch.setattr(manager, "get_device_identity_resolver", lambda *_: resolver)
        flows = manager.FlowManager(*[str(tmp_path / d) for d in ("f", "t", "d")])
        flows.create_flow(make(models))
        yield SimpleNamespace(models=models, flows=flows, executor=executor)


def make(models, **fields):
    data = {
        "flow_id": "f",
        "device_id": DEVICE,
        "name": "Before",
        "steps": [{"step_type": "wait", "duration": 1}],
        "auto_wake_before": False,
        "auto_sleep_after": False,
        "start_from_current_screen": True,
        **fields,
    }
    return models.SensorCollectionFlow(**data)


def run(home, meanwhile):
    async def wait(*_):
        meanwhile()
        return True

    ex = object.__new__(home.executor.FlowExecutor)
    ex.adb_bridge = SimpleNamespace(
        get_current_activity=AsyncMock(return_value="com.app/.Main")
    )
    ex.flow_manager = home.flows
    ex.execution_history = Mock()
    ex.performance_monitor = None
    ex._variable_context = {}
    ex.step_handlers = {"wait": wait}
    flow = home.flows.get_flow(DEVICE, "f")
    return asyncio.run(ex.execute_flow(flow, force_execute=True))


def test_an_edit_during_a_run_is_kept(home):
    steps = [{"step_type": "wait", "duration": 7}]
    edited = make(home.models, name="After", enabled=False, steps=steps)
    assert run(home, lambda: home.flows.update_flow(edited)).success
    saved = home.flows.get_flow(DEVICE, "f")
    assert (saved.name, saved.enabled, saved.steps[0].duration) == ("After", False, 7)
    assert saved.execution_count == saved.success_count == 1
    assert saved.last_success and saved.last_executed


def test_a_run_without_an_edit_is_saved_as_before(home):
    run(home, lambda: None)
    saved = home.flows.get_flow(DEVICE, "f")
    assert saved.name == "Before" and saved.execution_count == 1


def test_a_flow_deleted_during_a_run_stays_deleted(home):
    run(home, lambda: home.flows.delete_flow(DEVICE, "f"))
    assert home.flows.get_flow(DEVICE, "f") is None


def test_every_run_field_is_a_field_of_a_flow(home):
    names = set(home.models.RUN_STATE_FIELDS)
    assert names <= set(home.models.SensorCollectionFlow.model_fields)
    ran = make(home.models)
    ran.last_executed = datetime.now(timezone.utc)
    ran.execution_count = 4
    home.flows.save_run_state(ran)
    assert home.flows.get_flow(DEVICE, "f").execution_count == 4
