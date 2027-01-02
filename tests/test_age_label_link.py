"""A sensor can use the age label another sensor read earlier in the run (#26).

MySEAT: the label is at the top of the page and gone once the battery is visible.
Here the overview has the label (read by "range") and the detail page the value
of "detail_soc", which links to "range".
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_reading_check import (  # noqa: F401  (env is a fixture)
    BACK,
    DEVICE,
    OPEN,
    Phone,
    Run,
    compare,
    element,
    env,
    read,
    visit,
)

PATTERN = "Letzte Aktualisierung:.*"
LABEL = "Letzte Aktualisierung: vor 37 Minuten"
START = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
STEPS = [read("range"), OPEN, read("detail_soc")]


class CarPhone(Phone):
    """One minute passes with every dump."""

    def __init__(self, *visits, labels=(LABEL,), detail_app=None, **kwargs):
        super().__init__(*(visits or [visit()]), **kwargs)
        self.labels = labels
        self.detail_app = detail_app
        self.now = START
        self.on_dump = lambda: None

    async def get_ui_elements(self, device, **kwargs):
        elements = await super().get_ui_elements(device, **kwargs)
        self.on_dump()
        self.now += timedelta(minutes=1)
        if self.page == "overview":
            elements += [element("", t, 1500 + i) for i, t in enumerate(self.labels)]
        elif self.detail_app:
            elements = [{**e, "package": self.detail_app} for e in elements]
        return elements


@pytest.fixture
def car(env, tmp_path, monkeypatch):  # noqa: F811
    run = Run(env, tmp_path)
    run.change = lambda sensor_id, **fields: change(run, sensor_id, **fields)
    run.change("range", source_time_pattern=PATTERN)
    run.change("detail_soc", source_time_sensor="range")

    def go(phone, steps=STEPS, **kwargs):
        monkeypatch.setattr(
            "core.sensors.freshness.utcnow", lambda: phone.now, raising=True
        )
        return Run.__call__(run, phone, steps, **kwargs)

    run.go = go
    run.time = lambda i="detail_soc": sensor(run, i).freshness.source_time
    return run


def sensor(run, sensor_id):
    return run.sensors().get_sensor(DEVICE, sensor_id)


def change(run, sensor_id, **fields):
    manager = run.sensors()
    stored = manager.get_sensor(DEVICE, sensor_id)
    manager.update_sensor(stored.model_copy(update=fields))


# ---------- the time is taken over ----------


def test_the_label_from_the_other_page_counts(car):
    result = car.go(CarPhone())
    assert result.success, result.error_message
    f = sensor(car, "detail_soc").freshness
    # 38 minutes before the label was on the screen, not before the value was
    assert f.source_time == START - timedelta(minutes=38) == car.time("range")
    assert f.source_text == LABEL
    assert f.last_success > START
    assert f.capture_status == "ok"


@pytest.mark.parametrize("order", [("range", "soc"), ("soc", "range")])
def test_both_on_one_screen_in_any_order(car, order):
    car.change("soc", source_time_sensor="range")
    car.go(CarPhone(), [read(*order)])
    assert car.time("soc") == car.time("range") is not None


def test_it_is_published(car):
    phone = CarPhone()
    car.go(phone)
    attributes = car.env.executor.freshness.freshness_attributes(
        sensor(car, "detail_soc")
    )
    assert attributes["source_time"] == car.time("range").isoformat()
    assert attributes["source_text"] == LABEL


# ---------- otherwise it is unknown ----------


def known_before(car):
    """A good run first: its time must not survive a later run without a label."""
    car.go(CarPhone())
    assert car.time() is not None


def test_a_label_read_later_does_not_count(car):
    known_before(car)
    phone = CarPhone()
    phone.page = "detail"
    car.go(phone, [read("detail_soc"), BACK, read("range")])
    assert car.time("range") is not None and car.time() is None


def test_a_label_from_an_earlier_run_does_not_count(car):
    known_before(car)
    car.go(CarPhone(), [OPEN, read("detail_soc")])
    assert car.time() is None
    assert sensor(car, "detail_soc").freshness.source_text is None


@pytest.mark.parametrize(
    "labels",
    [
        (),
        ("Letzte Aktualisierung: -",),
        ("Letzte Aktualisierung: vor kurzem irgendwann",),
        (LABEL, "Letzte Aktualisierung: vor 2 Stunden"),
    ],
)
def test_an_unclear_label_does_not_count(car, labels):
    known_before(car)
    result = car.go(CarPhone(labels=labels))
    assert result.success
    assert car.time() is None
    assert car.status("detail_soc")[1] == "ok"


def test_a_failed_read_of_the_label_sensor_does_not_count(car):
    known_before(car)
    car.go(CarPhone(visit(range=None)))
    assert car.status("range")[1] == "failed"
    assert car.time("range") is not None  # Kept with its last good value
    assert car.time() is None


def test_a_failed_screenshot_does_not_count(car):
    phone = CarPhone(visit(), visit())
    screenshot = phone.capture_screenshot
    calls = []

    async def second_fails(device):
        calls.append(1)
        return None if len(calls) == 2 else await screenshot(device)

    phone.capture_screenshot = second_fails
    ex_steps = [read("range"), {"step_type": "wait", "duration": 1}, *STEPS]
    car.go(phone, ex_steps)
    assert car.time() is None


def test_another_app_does_not_count(car):
    known_before(car)
    car.go(CarPhone(detail_app="com.example.other"))
    assert car.time() is None


def test_another_device_does_not_count(car):
    labels = car.env.executor.age_labels.AgeLabels()
    screen = [element("", LABEL, 0)]
    here, there = sensor(car, "detail_soc"), sensor(car, "range")
    there.device_id = "192.0.2.99:5555"
    car.env.executor.source_time.record_from_label(there, screen, START)
    labels.note(there, screen, START)
    labels.record(here, screen, START)
    assert here.freshness.source_time is None
    here.stable_device_id = there.stable_device_id = "SERIAL"  # Only the port moved
    labels.record(here, screen, START)
    assert here.freshness.source_time == START - timedelta(minutes=38)


def test_a_screen_without_app_names_does_not_count(car):
    app_of = car.env.executor.age_labels.app_of
    assert app_of([]) is app_of(None) is app_of([{"text": "x"}]) is None
    assert app_of([{"package": "a"}, {"package": "b"}]) is None
    assert app_of([{"package": "a"}, {"package": ""}]) == "a"  # Some web views


def test_no_chains(car):
    car.change("soc", source_time_sensor="detail_soc")
    car.go(CarPhone(), [*STEPS, BACK, read("soc")])
    assert car.time() is not None and car.time("soc") is None


def test_without_tracking_nothing_is_stored(car):
    car.change("detail_soc", track_freshness=False)
    car.go(CarPhone())
    assert sensor(car, "detail_soc").freshness is None


# ---------- working with the rest of a run ----------


@pytest.mark.parametrize("due", ["detail_soc", "none"])
def test_the_label_sensor_is_read_when_a_linked_one_is_due(car, due):
    """Intervals differ, so the label sensor itself may not be due."""
    known_before(car)
    now = datetime.now(timezone.utc)
    for i in ("range", "detail_soc"):
        old = now - timedelta(hours=1) if i == due else now
        car.change(i, last_updated=old)
    phone = CarPhone()
    car.go(phone, force=False)
    if due == "none":
        assert not car.published
    else:
        assert car.time() == START - timedelta(minutes=38)
        assert set(car.published) == {"range", "detail_soc"}


@pytest.mark.parametrize("linked_is_due", [True, False])
def test_the_label_page_is_not_skipped_if_it_is_needed(car, linked_is_due):
    now = datetime.now(timezone.utc)
    car.change("range", last_updated=now)
    car.change("detail_soc", last_updated=None if linked_is_due else now)
    ex = object.__new__(car.env.executor.FlowExecutor)
    ex.sensor_manager = car.sensors()
    tap = {"step_type": "tap", "x": 1, "y": 1}
    steps = [tap, read("range"), tap, read("detail_soc")]
    flow = SimpleNamespace(
        device_id=DEVICE,
        steps=[car.env.models.FlowStep(**s) for s in steps],
        update_interval_seconds=60,
    )
    expected = set() if linked_is_due else {0, 1, 2, 3}
    assert ex._analyze_skippable_steps(flow) == expected


def test_a_linked_sensor_that_becomes_due_during_the_run(car):
    now = datetime.now(timezone.utc)
    car.change("range", last_updated=now - timedelta(seconds=5))
    car.change("detail_soc", last_updated=now - timedelta(seconds=25))
    phone = CarPhone()
    tap = phone.tap

    async def slow_tap(*args):
        car.change("detail_soc", last_updated=now - timedelta(seconds=61))
        await tap(*args)

    phone.tap = slow_tap
    car.go(phone, force=False)
    assert set(car.published) == {"range", "detail_soc"}
    assert car.time() == car.time("range") is not None


def test_the_value_comes_from_a_fresh_dump(car):
    phone = CarPhone()
    car.go(phone)
    assert all(phone.fresh)  # Label, strict tap and value


@pytest.mark.parametrize("detail, known", [("68 %", True), ("60 %", False)])
def test_a_label_sensor_held_back_by_a_comparison(car, detail, known):
    check = compare(dependent_sensor_ids=["range", "error"])
    car.change("error", source_time_sensor="range")
    car.change("detail_soc", source_time_sensor=None)
    steps = [read("soc", "range"), OPEN, read("detail_soc", "error"), check]
    car.go(CarPhone(visit(detail=detail)), steps)
    f = sensor(car, "error").freshness
    assert bool(f.source_time) is known
    if known:
        assert f.source_time == START - timedelta(minutes=38)


def test_a_rejected_label_sensor_does_not_count_afterwards(car):
    check = compare(dependent_sensor_ids=["range"])
    steps = [read("soc", "range"), OPEN, read("detail_soc"), check, read("error")]
    car.change("error", source_time_sensor="range")
    car.go(CarPhone(visit(detail="60 %")), steps)
    assert car.status("error")[1] == "ok" and car.time("error") is None


def test_a_label_that_is_gone_the_second_time_does_not_count(car):
    car.change("error", source_time_sensor="range")
    car.change("detail_soc", source_time_sensor=None)
    again = [BACK, read("soc", "range"), OPEN, read("detail_soc", "error")]
    steps = [read("soc", "range"), OPEN, read("detail_soc", "error")]
    phone = CarPhone(visit(detail="60 %"), visit(range=None))
    result = car.go(phone, [*steps, compare(reread_steps=again)])
    assert result.success, result.error_message
    assert car.status("range")[1] == "failed"
    assert car.status("error")[1] == "ok" and car.time("error") is None


def test_a_label_read_after_a_held_back_value_does_not_count(car):
    """Both are published at the end, but the value was read first."""
    car.change("error", source_time_sensor="range")
    car.change("detail_soc", source_time_sensor=None)
    check = compare(dependent_sensor_ids=["error", "range"])
    phone = CarPhone()
    phone.page = "detail"
    car.go(phone, [read("detail_soc", "error"), BACK, read("soc", "range"), check])
    assert car.time("range") is not None
    assert car.status("error")[1] == "ok" and car.time("error") is None


def test_the_old_updater_leaves_it_unknown(car):
    import core.sensors.sensor_updater as module

    known_before(car)
    updater = object.__new__(module.SensorUpdater)
    updater.sensor_manager = SimpleNamespace(update_sensor=Mock())
    updater.text_extractor = car.env.extractor
    updater.mqtt_manager = SimpleNamespace(publish_sensor_update=AsyncMock())
    linked = sensor(car, "detail_soc")
    ui = [element("detail_soc", "57 %", 0), element("", LABEL, 200)]
    asyncio.run(updater._update_sensor(linked, b"", ui, START))
    updater.mqtt_manager.publish_sensor_update.assert_awaited_once()
    assert linked.freshness.source_time is None


# ---------- saving, editing, importing ----------


def definition(car, **fields):
    data = sensor(car, "detail_soc").model_dump(mode="json")
    return car.env.sensors.SensorDefinition(**{**data, **fields})


def test_bad_links_are_refused(car):
    with pytest.raises(ValueError, match="not both"):
        definition(car, source_time_pattern=PATTERN)
    with pytest.raises(ValueError, match="another sensor"):
        definition(car, source_time_sensor="detail_soc")
    assert definition(car, source_time_sensor=" ").source_time_sensor is None


def edited(car, **sent):
    stored = sensor(car, "detail_soc")
    left_out = {"freshness", "source_time_pattern", "source_time_sensor"}
    body = stored.model_dump(mode="json", exclude=left_out)
    incoming = car.env.sensors.SensorDefinition(**{**body, **sent})
    car.env.executor.freshness.carry_over_state(incoming, stored)
    return incoming


def test_an_edit_keeps_the_link_and_a_new_one_drops_the_old_time(car):
    car.go(CarPhone())
    same = edited(car)
    assert same.source_time_sensor == "range" and same.freshness.source_time
    for sent in ({"source_time_sensor": None}, {"source_time_sensor": "soc"}):
        assert edited(car, **sent).freshness.source_time is None
    label = edited(car, source_time_pattern=PATTERN)
    assert label.source_time_sensor is None and label.freshness.source_time is None


def test_links_follow_imported_sensors(car):
    from services.sensor_transfer import SensorImporter, export_device_sensors

    manager = car.sensors()
    raw = export_device_sensors(manager, DEVICE)["sensors"]
    raw.sort(key=lambda s: s["sensor_id"] == "range")  # The link comes first
    other = "192.0.2.20:5555"
    result = SensorImporter(manager, other, None, lambda _s: None).run(raw)
    assert not result.errors
    copies = {s.friendly_name: s for s in manager.get_all_sensors(other)}
    assert copies["range"].sensor_id != "range"
    assert copies["detail_soc"].source_time_sensor == copies["range"].sensor_id
    assert manager.get_sensor(DEVICE, "detail_soc").source_time_sensor == "range"

    # Only the linked one is new, the label sensor is a duplicate
    for skip in (True, False):
        linked = {s.friendly_name: s for s in manager.get_all_sensors(other)}
        manager.delete_sensor(other, linked["detail_soc"].sensor_id)
        SensorImporter(
            manager, other, None, lambda _s: None, skip_duplicates=skip
        ).run(raw)
        again = {s.friendly_name: s for s in manager.get_all_sensors(other)}
        assert again["detail_soc"].source_time_sensor == copies["range"].sensor_id


def test_links_follow_a_changed_address(tmp_path):
    from utils.device_migrator import DeviceMigrator

    old, new = "192.0.2.10:5555", "192.0.2.11:5555"
    ids = ["192_0_2_10_5555_sensor_a", "192_0_2_10_5555_sensor_b"]
    sensors = [{"sensor_id": ids[0]}, {"sensor_id": ids[1], "source_time_sensor": ids[0]}]
    (tmp_path / "sensors_192_0_2_10_5555.json").write_text(
        json.dumps({"device_id": old, "sensors": sensors})
    )
    migrator = DeviceMigrator(str(tmp_path), str(tmp_path / "config"))
    migrator.migrate_device_config(old, new, "SERIAL")
    a, b = json.loads((tmp_path / "sensors_192_0_2_11_5555.json").read_text())["sensors"]
    assert b["source_time_sensor"] == a["sensor_id"] == "192_0_2_11_5555_sensor_a"


def test_links_follow_a_move_to_stable_ids(tmp_path):
    from utils.device_data_migrator import DeviceDataMigrator

    label, linked = "192_0_2_10_5555_sensor_a", "192_0_2_10_5555_sensor_b"
    sensors = [{"sensor_id": label}, {"sensor_id": linked, "source_time_sensor": label}]
    path = tmp_path / "sensors_192_0_2_10_5555.json"
    path.write_text(json.dumps({"device_id": DEVICE, "sensors": sensors}))
    migrator = DeviceDataMigrator(str(tmp_path), str(tmp_path / "flows"))
    migrator._migrate_sensor_file(path, {"192_0_2_10_5555": "SERIAL"}, dry_run=False)
    moved = json.loads((tmp_path / "sensors_SERIAL.json").read_text())["sensors"]
    assert moved[1]["source_time_sensor"] == moved[0]["sensor_id"] == "SERIAL_sensor_a"


def test_a_real_dump_names_the_app(monkeypatch):
    from core.adb.adb_bridge import ADBBridge

    xml = (
        "<?xml version='1.0'?><hierarchy><node package='com.car' text='a'"
        " bounds='[0,0][9,9]'><node package='com.car' text='b'"
        " bounds='[0,0][9,9]'/></node></hierarchy>"
    )
    bridge = Mock()
    connection = SimpleNamespace(shell=AsyncMock())
    bridge._resolve_device_connection = AsyncMock(return_value=(connection, DEVICE))
    bridge._get_device_lock = lambda _i: asyncio.Lock()
    bridge._run_shell_adaptive = AsyncMock(return_value=xml)
    bridge._parse_bounds = lambda _b: {}
    elements = asyncio.run(
        ADBBridge.get_ui_elements(bridge, DEVICE, force_refresh=True)
    )
    assert [e["package"] for e in elements] == ["com.car", "com.car"]
