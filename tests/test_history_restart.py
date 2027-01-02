"""The run history must still be there after a restart.

It was saved in the container of the Home Assistant app, which a restart can
replace. And for a flow ID with "_", as the wizard makes them, the first run
after a restart replaced the saved history.
"""

import importlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
WIZARD_ID = "flow_PIXEL8A_1767000000000"


@pytest.fixture(scope="module")
def backend():
    with pytest.MonkeyPatch.context() as mp, patch.dict(sys.modules):
        mp.syspath_prepend(str(BACKEND))
        yield SimpleNamespace(
            history=importlib.import_module("core.flows.flow_execution_history"),
            service=importlib.import_module("services.flow_service"),
        )


@pytest.fixture
def start(backend, tmp_path, monkeypatch):
    """Start the server: load what is saved, as main.py does"""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return backend.history.FlowExecutionHistory


def log(backend, number, flow_id=WIZARD_ID):
    return backend.history.FlowExecutionLog(
        execution_id=str(number),
        flow_id=flow_id,
        device_id="PIXEL8A",
        started_at="2026-12-30T10:00:00",
        steps=[backend.history.FlowStepLog(0, "wait", None, "2026-12-30T10:00:00")],
    )


def ids(history, flow_id=WIZARD_ID):
    return [entry.execution_id for entry in history.get_history(flow_id, limit=200)]


def test_history_is_in_the_folder_that_outlives_the_container(
    backend, start, tmp_path
):
    start().add_execution(log(backend, 1))
    assert (tmp_path / "flow-history" / f"{WIZARD_ID}.json").exists()


@pytest.mark.parametrize("flow_id", [WIZARD_ID, "192.168.1.2:5555/a_b", "plain"])
@pytest.mark.parametrize("look_first", [False, True])
def test_a_run_after_a_restart_adds_to_the_history(backend, start, flow_id, look_first):
    before = start()
    for number in range(5):
        before.add_execution(log(backend, number, flow_id))

    after = start()
    assert list(after._cache) == [flow_id]
    if look_first:
        assert ids(after, flow_id) == ["0", "1", "2", "3", "4"]
    after.add_execution(log(backend, 5, flow_id))
    assert ids(start(), flow_id) == ["0", "1", "2", "3", "4", "5"]


def test_a_file_that_appeared_after_the_start_is_not_replaced(backend, start):
    running = start()
    start().add_execution(log(backend, 1))
    running.add_execution(log(backend, 2))
    assert ids(start()) == ["1", "2"]


def test_only_the_latest_100_are_kept(backend, start):
    history = start()
    for number in range(103):
        history.add_execution(log(backend, number))
    kept = [str(n) for n in range(3, 103)]
    assert ids(history) == kept
    assert ids(start()) == kept


@pytest.mark.parametrize("content", ['[{"execution_id": "1", ', '[{"new_field": 1}]'])
def test_an_unreadable_file_is_kept(backend, start, tmp_path, content):
    folder = tmp_path / "flow-history"
    folder.mkdir()
    (folder / f"{WIZARD_ID}.json").write_text(content)

    history = start()
    history.add_execution(log(backend, 1))
    assert ids(start()) == ["1"]
    assert (folder / f"{WIZARD_ID}.json.unreadable").read_text() == content


def test_a_failed_save_leaves_the_old_file(backend, start):
    history = start()
    history.add_execution(log(backend, 1))
    with patch("os.replace", side_effect=OSError("disk full")):
        history.add_execution(log(backend, 2))
    assert ids(start()) == ["1"]


@pytest.mark.parametrize("on_another_device", [False, True])
def test_deleting_a_flow_deletes_its_history(
    backend, start, tmp_path, on_another_device
):
    history = start()
    history.add_execution(log(backend, 1))
    history.add_execution(log(backend, 2, "other"))
    flows = Mock()
    flows.get_all_flows.return_value = [SimpleNamespace(flow_id="other")]
    if on_another_device:
        flows.get_all_flows.return_value.append(SimpleNamespace(flow_id=WIZARD_ID))
    service = backend.service.FlowService(
        flows, SimpleNamespace(execution_history=history)
    )

    flows.delete_flow.return_value = False
    with pytest.raises(backend.service.HTTPException):
        service.delete_flow("PIXEL8A", WIZARD_ID)
    assert ids(history) == ["1"]

    flows.delete_flow.return_value = True
    service.delete_flow("PIXEL8A", WIZARD_ID)
    left = ["1"] if on_another_device else []
    assert ids(history) == ids(start()) == left
    assert ids(history, "other") == ["2"]
    saved = json.loads((tmp_path / "flow-history" / "other.json").read_text())
    assert len(saved) == 1


def test_a_flow_deleted_during_its_run_stays_deleted(backend, start):
    history = start()
    running = log(backend, 1)
    running.started_at = datetime.now().isoformat()
    history.delete_history(WIZARD_ID)
    history.add_execution(running)
    assert ids(start()) == []

    # The ID can be used again
    new = log(backend, 2)
    new.started_at = (datetime.now() + timedelta(seconds=1)).isoformat()
    history.add_execution(new)
    assert ids(start()) == ["2"]
