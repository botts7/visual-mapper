"""Sensors a run should have read but never got to (#26).

The tester's case: the overview is read, but the detail page never opens. The
overview readings stay valid, and the detail sensor must not look freshly read.
"""

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_age_label_link import CarPhone, car, change, sensor  # noqa: F401
from test_reading_check import (  # noqa: F401  (env is a fixture)
    DEVICE,
    OPEN,
    STEPS,
    compare,
    env,
    read,
    visit,
)

PLAIN_TAP = {"step_type": "tap", "element": {"text": "Details"}}
LATER = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
FLOW = [read("range"), OPEN, read("detail_soc")]


def later(phone):
    phone.now = LATER
    return phone


def stuck():
    """The way to the detail page is missing."""
    return later(CarPhone(tap_works=False))


def freshness(car, sensor_id="detail_soc"):  # noqa: F811
    return sensor(car, sensor_id).freshness


def assert_not_reached(car, before=None, failures=1):  # noqa: F811
    f = freshness(car)
    assert (f.capture_status, f.failure_reason) == ("failed", "not_reached")
    assert f.consecutive_failures == failures
    for field in ("last_attempt", "last_success", "source_time", "confirmed_value"):
        assert getattr(f, field) == getattr(before, field, None), field


def test_the_detail_page_never_opens(car):  # noqa: F811
    car.go(CarPhone(), FLOW)
    before = freshness(car)
    assert before.capture_status == "ok" and before.last_success

    result = car.go(stuck(), FLOW)
    assert not result.success
    assert car.published == {"range": ["300"]}
    assert freshness(car, "range").capture_status == "ok"
    assert freshness(car, "range").last_success > LATER
    assert_not_reached(car, before)
    assert sensor(car, "detail_soc").current_value == "68"

    car.go(stuck(), FLOW)
    assert_not_reached(car, before, failures=2)

    car.go(later(CarPhone()), FLOW)
    f = freshness(car)
    assert (f.capture_status, f.failure_reason) == ("ok", None)
    assert f.consecutive_failures == 0 and f.last_success > LATER


def test_never_read_before(car):  # noqa: F811
    car.go(stuck(), FLOW)
    assert_not_reached(car)


def test_it_is_published(car, monkeypatch):  # noqa: F811
    sent = {}

    async def persist(self, s):
        self.sensor_manager.update_sensor(s)
        sent[s.sensor_id] = car.env.executor.sensor_attributes(s)

    monkeypatch.setattr(car.env.executor.FlowExecutor, "_persist_failed_read", persist)
    car.go(stuck(), FLOW)
    assert list(sent) == ["detail_soc"]
    assert sent["detail_soc"]["failure_reason"] == "not_reached"


@pytest.mark.parametrize("stop", [True, False])
def test_an_ordinary_tap(car, stop):  # noqa: F811
    """Without stop_on_error the flow goes on and looks for the sensor."""
    car.go(stuck(), [read("range"), PLAIN_TAP, read("detail_soc")], stop_on_error=stop)
    f = freshness(car)
    assert f.failure_reason == ("not_reached" if stop else "element_not_found")
    assert (f.last_attempt is None) is stop


def test_a_tried_sensor_keeps_its_own_reason(car):  # noqa: F811
    steps = [read("range", "detail_soc"), OPEN, read("detail_soc")]
    car.go(stuck(), steps)
    f = freshness(car)
    assert f.failure_reason == "element_not_found" and f.consecutive_failures == 1


def test_a_sensor_read_earlier_in_the_run_stays_ok(car):  # noqa: F811
    car.go(stuck(), [read("range", "soc"), OPEN, read("detail_soc", "soc")])
    assert freshness(car, "soc").capture_status == "ok"


def test_a_held_back_reading_keeps_its_own_reason(car):  # noqa: F811
    phone = later(CarPhone())
    missing = {"step_type": "tap", "strict": True, "element": {"text": "Gone"}}
    car.go(phone, [*STEPS, missing, compare()])
    assert freshness(car, "error").failure_reason == "not_compared"
    assert freshness(car, "error").consecutive_failures == 1


@pytest.mark.parametrize("due", [True, False])
def test_only_sensors_that_were_due(car, due):  # noqa: F811
    car.go(CarPhone(), FLOW)
    age = timedelta(hours=1) if due else timedelta(0)
    change(car, "detail_soc", last_updated=datetime.now(timezone.utc) - age)
    change(car, "range", last_updated=None)
    car.go(stuck(), FLOW, force=False)
    assert freshness(car).capture_status == ("failed" if due else "ok")


def test_a_compared_sensor_is_read_even_if_not_due(car):  # noqa: F811
    car.go(CarPhone(), [*STEPS, compare()])
    for sensor_id in ("soc", "detail_soc", "error"):
        change(car, sensor_id, last_updated=datetime.now(timezone.utc))
    car.go(stuck(), [*STEPS, compare()], force=False)
    assert freshness(car).failure_reason == "not_reached"


def test_a_label_sensor_is_read_for_a_linked_one(car):  # noqa: F811
    """Its own interval is not over, but the due sensor needs its label."""
    car.go(CarPhone(), FLOW)
    change(car, "range", last_updated=datetime.now(timezone.utc))
    change(car, "detail_soc", last_updated=None)
    missing = {"step_type": "tap", "strict": True, "element": {"text": "Gone"}}
    car.go(later(CarPhone()), [missing, *FLOW], force=False)
    assert freshness(car, "range").failure_reason == "not_reached"


@pytest.mark.parametrize("retry", [False, True])
def test_a_reading_that_could_not_be_saved(car, retry, monkeypatch):  # noqa: F811
    """It was read and published, so it was reached. The others are saved."""
    Manager = car.env.manager.SensorManager
    save = Manager.update_sensor

    failed = []

    def update(self, s):
        if s.sensor_id == "range" and not failed:
            failed.append(s)
            raise ValueError("deleted")
        return save(self, s)

    step = {**read("range", "soc"), "retry_on_failure": retry}
    with monkeypatch.context() as mp:
        mp.setattr(Manager, "update_sensor", update)
        result = car.go(CarPhone(), [step])
    assert result.success is retry
    assert car.published == {"range": ["300"], "soc": ["68"]}
    assert freshness(car, "soc").capture_status == "ok"
    assert freshness(car, "range") is None


def test_a_failed_save_is_not_called_not_reached(car, monkeypatch):  # noqa: F811
    Executor = car.env.executor.FlowExecutor
    persisted = []

    async def persist(self, s):
        persisted.append((s.sensor_id, s.freshness.failure_reason))  # Not saved

    monkeypatch.setattr(Executor, "_persist_failed_read", persist)
    phone = CarPhone(visit(soc=None))
    car.go(phone, [read("soc")])
    phone.capture_screenshot = AsyncMock(return_value=None)
    car.go(phone, [read("range")])
    assert persisted == [("soc", "element_not_found"), ("range", "screenshot_failed")]


def test_read_by_something_else_meanwhile(car):  # noqa: F811
    phone = stuck()
    phone.on_dump = lambda: car.change(
        "detail_soc",
        freshness=car.env.executor.freshness.SensorFreshness(
            last_attempt=LATER, capture_status="ok"
        ),
    )
    car.go(phone, FLOW)
    assert freshness(car).capture_status == "ok"


def test_a_branch_that_was_not_taken_does_not_count(car):  # noqa: F811
    branch = {
        "step_type": "conditional",
        "condition": "element_exists:text=Nowhere",
        "true_steps": [read("detail_soc")],
    }
    car.go(later(CarPhone()), [read("range"), branch])
    assert freshness(car) is None


def test_untracked_sensors_are_left_alone(car):  # noqa: F811
    change(car, "detail_soc", track_freshness=False, source_time_sensor=None)
    car.go(stuck(), FLOW)
    assert freshness(car) is None


def test_the_screen_does_not_wake(car):  # noqa: F811
    phone = stuck()
    phone.ensure_screen_on = AsyncMock(return_value=False)
    car.go(phone, FLOW, auto_wake_before=True, verify_screen_on=True)
    assert_not_reached(car)
    assert freshness(car, "range").failure_reason == "not_reached"


def test_a_cancelled_run(car):  # noqa: F811
    phone = stuck()
    phone.ensure_screen_on = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        car.go(phone, FLOW, auto_wake_before=True)
    assert_not_reached(car)


@pytest.mark.parametrize("wakes", [True, False])
def test_combined_flows(car, wakes, monkeypatch):  # noqa: F811
    """The first step of the group fails, so no sensor of either flow is read."""
    Flow = car.env.models.SensorCollectionFlow
    flows = [
        Flow(
            flow_id=name,
            device_id=DEVICE,
            name=name,
            steps=[{"step_type": "launch_app", "package": "com.example.car"}, read(name)],
        )
        for name in ("range", "detail_soc")
    ]
    group = SimpleNamespace(
        flows=flows,
        group_id="group",
        app_package="com.example.car",
        estimated_savings_seconds=0,
    )
    # Not due itself, but the other one needs its label
    change(car, "range", last_updated=datetime.now(timezone.utc))
    executor = object.__new__(car.env.executor.FlowExecutor)
    executor.sensor_manager = car.sensors()
    executor.flow_manager = SimpleNamespace(save_run_state=lambda _flow: None)
    executor.mqtt_manager = SimpleNamespace(publish_attributes=AsyncMock())
    executor.adb_bridge = SimpleNamespace(
        ensure_screen_on=AsyncMock(return_value=wakes)
    )

    async def launch(_device, step, result):
        result.launch_failed = True
        return False

    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    executor._execute_single_step = launch
    package = car.env.executor.__name__.rsplit(".", 1)[0]
    importlib.import_module(f"{package}.flow_consolidation")
    monkeypatch.setattr(
        f"{package}.flow_consolidation.FlowConsolidator.build_consolidated_steps",
        lambda _self, _group: [s for f in flows for s in f.steps],
    )
    result = asyncio.run(executor.execute_consolidated_flows(group))
    assert not result.success
    assert_not_reached(car)
    assert freshness(car, "range").failure_reason == "not_reached"
