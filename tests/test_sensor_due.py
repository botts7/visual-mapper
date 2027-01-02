"""A flow and its sensors with the same interval (#27).

The tester ran a flow every 1,800 seconds with sensors that also had 1,800. Every
second run came a few seconds before they were due and read nothing, but the
history called it a success.
"""

import asyncio
import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_reading_check import (  # noqa: F401  (env and run are fixtures)
    DEVICE,
    OPEN,
    Phone,
    env,
    read,
    run,
    visit,
)

START = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
TAP = {"step_type": "tap", "x": 1, "y": 1}
ONE_PAGE = [read("soc", "range")]


class Clock:
    """Time passes only when the phone is read, or between runs."""

    def __init__(self, run, monkeypatch):  # noqa: F811
        self.now = START
        self.run = run

        class Now(datetime):
            @classmethod
            def utcnow(cls):
                return self.now.replace(tzinfo=None)

        monkeypatch.setattr(run.env.executor.sensor_due, "datetime", Now)
        monkeypatch.setattr("core.sensors.freshness.utcnow", lambda: self.now)
        monkeypatch.setattr(run.env.executor.sensor_due, "_run_starts", {})

    def flow(self, steps=ONE_PAGE, every=1800, delay=8, **options):
        phone = Phone(visit())
        dump = phone.get_ui_elements

        async def slow_dump(*args, **kwargs):
            self.now += timedelta(seconds=delay)
            return await dump(*args, **kwargs)

        phone.get_ui_elements = slow_dump
        return self.run(
            phone, steps, force=False, update_interval_seconds=every, **options
        )

    def reads(self, runs, every=1800, delays=(8,), late=(0,), **options):
        """Which runs read something: R for read, - for nothing due."""
        seen = ""
        for i in range(runs):
            self.now = START + timedelta(seconds=every * i + late[i % len(late)])
            result = self.flow(every=every, delay=delays[i % len(delays)], **options)
            assert result.success, result.error_message
            assert result.nothing_due is (not self.run.published)
            seen += "R" if self.run.published else "-"
        return seen


def interval(run, seconds, *sensor_ids):  # noqa: F811
    manager = run.sensors()
    for sensor_id in sensor_ids or ("soc", "range", "detail_soc", "error"):
        sensor = manager.get_sensor(DEVICE, sensor_id)
        manager.update_sensor(
            sensor.model_copy(update={"update_interval_seconds": seconds})
        )


@pytest.fixture
def clock(run, monkeypatch):  # noqa: F811
    interval(run, 1800)
    return Clock(run, monkeypatch)


# ---------- which runs read ----------


def test_equal_intervals_read_on_every_run(clock):
    assert clock.reads(32) == "R" * 32


@pytest.mark.parametrize("every", [15, 60, 300])
def test_other_equal_intervals(clock, every):
    interval(clock.run, every)
    assert clock.reads(8, every=every) == "R" * 8


def test_uneven_runs(clock):
    """Slow apps and a queue: readings come 8 to 90 s after a varying start."""
    assert clock.reads(12, delays=(90, 8, 40), late=(0, 120, 0, 30)) == "R" * 12


@pytest.mark.parametrize("sensor, pattern", [(60, "RRRRRRRR"), (120, "R-R-R-R-")])
def test_a_reading_late_in_the_run(clock, sensor, pattern):
    """A slow app: 50 of the 60 s are over when the page is read."""
    interval(clock.run, sensor)
    assert clock.reads(8, every=60, delays=(50, 20)) == pattern


def test_after_a_restart(clock):
    """The start of the earlier run is gone, the time of the reading is not."""
    clock.flow()
    clock.run.env.executor.sensor_due._run_starts.clear()
    clock.now = START + timedelta(seconds=1800)
    assert not clock.flow().nothing_due


def test_a_sensor_that_becomes_due_during_a_long_run(clock):
    steps = [read("range"), OPEN, read("detail_soc")]
    interval(clock.run, 60, "range")
    interval(clock.run, 600, "detail_soc")
    clock.flow(steps, every=60)
    clock.now = START + timedelta(seconds=540)
    clock.flow(steps, every=60)
    assert set(clock.run.published) == {"range"}
    clock.now = START + timedelta(seconds=540)
    clock.flow(steps, every=60, delay=80)
    assert "detail_soc" in clock.run.published


@pytest.mark.parametrize(
    "every, sensor, pattern",
    [
        (900, 1800, "R-R-R-R-"),
        (600, 1800, "R--R--R-"),
        (60, 600, "R---------R---------R"),
        (1200, 1800, "R-R-R-R-"),
        (60, 90, "R-R-R-R-"),
        (1800, 60, "RRRR"),
    ],
)
def test_a_sensor_with_another_interval(clock, every, sensor, pattern):
    interval(clock.run, sensor)
    assert clock.reads(len(pattern), every=every) == pattern


def test_only_the_sensors_that_are_due(clock):
    interval(clock.run, 900, "range")
    clock.reads(2, every=900)
    assert set(clock.run.published) == {"range"}


def test_a_page_with_equal_intervals_is_not_skipped(clock):
    steps = [read("soc"), TAP, read("detail_soc")]
    assert clock.reads(4, steps=steps) == "RRRR"
    assert set(clock.run.published) == {"soc", "detail_soc"}


def test_just_read_is_not_read_again(clock):
    """For example a second start by hand."""
    clock.flow()
    clock.now += timedelta(seconds=800)
    assert clock.flow().nothing_due
    clock.now += timedelta(seconds=250)
    assert not clock.flow().nothing_due


def test_a_missed_early_reading_is_marked_not_reached(clock):
    """The plan (#26) uses the same rule as the capture step."""
    steps = [OPEN, read("detail_soc")]
    clock.flow(steps)
    clock.now = START + timedelta(seconds=1800)
    result = clock.run(
        Phone(visit(), tap_works=False),
        steps,
        force=False,
        update_interval_seconds=1800,
    )
    assert not result.success and not result.nothing_due
    assert clock.run.status("detail_soc")[1:] == ("failed", "not_reached")


def flow(every, *sensor_ids):
    step = SimpleNamespace(step_type="capture_sensors", sensor_ids=list(sensor_ids))
    return SimpleNamespace(steps=[step], update_interval_seconds=every)


def test_combined_flows_use_the_fastest_one_with_that_sensor(clock):
    due = clock.run.env.executor.sensor_due
    flows = [flow(600, "a", "b"), flow(60, "b"), flow(600, "b")]
    ago = START.replace(tzinfo=None) - timedelta(seconds=1600)
    sensor = SimpleNamespace(
        device_id=DEVICE,
        sensor_id="x",
        update_interval_seconds=1800,
        last_updated=ago,
    )
    intervals = due.RunIntervals(flows)
    assert intervals.is_due("a", sensor)  # From 1,530 s
    assert not intervals.is_due("b", sensor)  # From 1,773 s
    assert not intervals.is_due("elsewhere", sensor)
    assert intervals.is_due("a", None)


def test_combined_flows_read_on_every_run(clock, monkeypatch):
    clock.flow()  # Makes the executor's parts, and the first reading
    ex_module = clock.run.env.executor
    package = ex_module.__name__.rsplit(".", 1)[0]
    consolidation = importlib.import_module(f"{package}.flow_consolidation")
    models = clock.run.env.models
    flows = [
        models.SensorCollectionFlow(
            flow_id=i,
            device_id=DEVICE,
            name=i,
            steps=[read(i)],
            update_interval_seconds=1800,
        )
        for i in ("soc", "range")
    ]
    group = SimpleNamespace(
        flows=flows, group_id="g", app_package="app", estimated_savings_seconds=0
    )
    ex = object.__new__(ex_module.FlowExecutor)
    ex.adb_bridge = SimpleNamespace(ensure_screen_on=AsyncMock(return_value=True))
    ex.sensor_manager = clock.run.sensors()
    ex.flow_manager = Mock()
    asked = []

    async def step(device_id, step, result):
        for i in step.sensor_ids:
            s = ex.sensor_manager.get_sensor(device_id, i)
            asked.append(
                ex._sensor_needs_update(s, device_id, i, result.intervals)[0]
            )
        return True

    ex._execute_single_step = step
    monkeypatch.setattr(
        consolidation.FlowConsolidator,
        "build_consolidated_steps",
        lambda _self, _group: [s for f in flows for s in f.steps],
    )
    clock.now = START + timedelta(seconds=1790)  # Starts vary a little
    with patch("asyncio.sleep", AsyncMock()):
        asyncio.run(ex.execute_consolidated_flows(group))
    assert asked == [True, True]


# ---------- the history ----------


@pytest.fixture
def history(clock, tmp_path):
    module = importlib.import_module(
        f"{clock.run.env.executor.__name__.rsplit('.', 1)[0]}.flow_execution_history"
    )

    def store(result=None):
        """What the last run logged, saved and loaded again."""
        h = module.FlowExecutionHistory(str(tmp_path / "history"))
        h.add_execution(clock.run.history.add_execution.call_args.args[0])
        return module.FlowExecutionHistory(str(tmp_path / "history"))

    return SimpleNamespace(store=store, module=module, path=tmp_path / "history")


def test_a_run_with_nothing_due(clock, history):
    steps = [read("soc"), TAP, read("detail_soc")]
    clock.flow(steps)
    log = history.store().get_latest_execution("flow")
    assert log.success and not log.nothing_due
    assert [s.details for s in log.steps] == [
        {"due": ["soc"]},
        None,
        {"due": ["detail_soc"]},
    ]

    result = clock.flow(steps)
    assert result.success and result.nothing_due and not result.captured_sensors
    log = history.store().get_latest_execution("flow")
    assert log.success and log.nothing_due
    assert [s.details for s in log.steps] == [
        {"skipped": True, "not_due": ["soc"]},
        {"skipped": True},
        {"skipped": True, "not_due": ["detail_soc"]},
    ]
    assert [s.step_index for s in log.steps] == [0, 1, 2]


def test_a_partly_due_run_is_not_nothing_due(clock, history):
    clock.flow([read("soc")])
    result = clock.flow([read("soc", "range")])
    assert not result.nothing_due
    log = history.store().get_latest_execution("flow")
    assert not log.nothing_due
    assert log.steps[0].details == {"not_due": ["soc"], "due": ["range"]}


def test_a_deleted_sensor_is_not_nothing_due(clock, history):
    clock.flow([read("soc")])
    result = clock.flow([read("soc", "deleted")])
    assert not result.nothing_due
    assert not history.store().get_latest_execution("flow").nothing_due


def test_a_capture_inside_a_condition(clock, history):
    steps = [
        {
            "step_type": "conditional",
            "condition": "element_exists:text=Details",
            "true_steps": [read("soc")],
        }
    ]
    assert not clock.flow(steps).nothing_due
    assert clock.flow(steps).nothing_due
    assert history.store().get_latest_execution("flow").nothing_due


def test_a_flow_without_sensors_is_a_plain_success(clock, history):
    assert not clock.flow([TAP]).nothing_due
    assert not history.store().get_latest_execution("flow").nothing_due


def test_a_failed_run_is_a_failure(clock, history):
    clock.flow([read("soc")])
    missing = {"step_type": "tap", "strict": True, "element": {"text": "Gone"}}
    result = clock.flow([read("soc"), missing])
    assert not result.success and not result.nothing_due
    assert not history.store().get_latest_execution("flow").nothing_due


def test_an_older_version_can_read_the_file(clock, history):
    """0.4.14 drops a whole history file with a field it doesn't know."""
    clock.flow()
    clock.flow()
    history.store()
    (saved,) = json.loads((history.path / "flow.json").read_text())
    assert set(saved) == {
        "execution_id", "flow_id", "device_id", "started_at", "completed_at",
        "success", "error", "duration_ms", "triggered_by", "steps",
        "total_steps", "executed_steps",
    }  # fmt: skip
    assert set(saved["steps"][0]) == {
        "step_index", "step_type", "description", "started_at", "completed_at",
        "success", "error", "duration_ms", "details",
    }  # fmt: skip


def test_the_last_run_status(clock, history):
    clock.flow()
    clock.flow()
    h = history.store()
    log = h.get_latest_execution("flow")
    end = datetime.fromisoformat(log.completed_at).astimezone()
    assert h.last_run_had_nothing_due("flow", end)
    # A combined run is not in the history, so this entry is an older run
    assert not h.last_run_had_nothing_due("flow", end + timedelta(minutes=5))
    assert not h.last_run_had_nothing_due("flow", None)
    assert not h.last_run_had_nothing_due("other", end)
