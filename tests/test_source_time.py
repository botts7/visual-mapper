"""source_time from an app's age label (issue #26).

The label is a rounded window ("vor 4 Minuten" = 4 to 5 minutes), so
source_time is the oldest moment it allows and never looks too new.
"""

import asyncio
import importlib
import io
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

DEVICE = "192.0.2.10:5555"
SEAT = "Letzte Aktualisierung:.*|Soeben aktualisiert"


def at(hhmm):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 1, 15, h, m, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def modules():
    """Loaded once per file: reloading native libraries for every test is slow
    and can crash Python on Windows."""
    backend = Path(__file__).resolve().parents[1] / "backend"
    package = ModuleType("_source_time_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    load = importlib.import_module
    with pytest.MonkeyPatch.context() as mp, patch.dict(
        sys.modules, {package.__name__: package}
    ):
        mp.syspath_prepend(str(backend))
        yield dict(
            executor=load(f"{package.__name__}.flow_executor"),
            models=load(f"{package.__name__}.flow_models"),
            source_time=load("core.sensors.source_time"),
            freshness=load("core.sensors.freshness"),
            sensor_models=load("core.sensors.sensor_models"),
            extractor=load("core.sensors.text_extractor").TextExtractor(),
            updater=load("core.sensors.sensor_updater"),
            sensor_manager=load("core.sensors.sensor_manager"),
        )


@pytest.fixture
def env(modules, monkeypatch, tmp_path):
    return SimpleNamespace(
        **modules,
        new_manager=lambda: modules["sensor_manager"].SensorManager(str(tmp_path)),
        monkeypatch=monkeypatch,
    )


def make_sensor(env, pattern=SEAT, track=True):
    m = env.sensor_models
    return m.SensorDefinition(
        sensor_id="soc",
        device_id=DEVICE,
        friendly_name="soc",
        source=m.SensorSource(element_resource_id="id/soc"),
        extraction_rule=m.TextExtractionRule(method="numeric"),
        track_freshness=track,
        source_time_pattern=pattern,
    )


def screen(value, label=None, desc=None):
    ui = []
    if value is not None:
        ui.append({"text": value, "resource_id": "id/soc"})
    if label or desc:
        ui.append({"text": label or "", "content_desc": desc or "", "resource_id": ""})
    return ui


def capture(env, when, ui):
    """One real capture step; returns the sensor as reloaded from disk.
    when and ui can be functions, to move the clock during the step."""
    buf = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buf, format="PNG")
    env.monkeypatch.setattr(
        env.freshness, "utcnow", when if callable(when) else lambda: when
    )

    def find_element(ui_elements, resource_id, **_kwargs):
        hit = next((e for e in ui_elements if e["resource_id"] == resource_id), None)
        return SimpleNamespace(
            found=hit is not None, element=hit, bounds=None, confidence=1.0,
            method="stored_bounds", message="not on screen",
        )

    ex = object.__new__(env.executor.FlowExecutor)
    ex._session_captured_sensors = {}
    ex.adb_bridge = SimpleNamespace(
        get_current_activity=AsyncMock(return_value="com.app/.Main"),
        capture_screenshot=AsyncMock(return_value=buf.getvalue()),
        get_ui_elements=ui if callable(ui) else AsyncMock(return_value=ui),
        devices={},
    )
    ex.sensor_manager = env.new_manager()
    ex.element_finder = SimpleNamespace(find_element=find_element)
    ex.text_extractor = env.extractor
    ex.mqtt_manager = SimpleNamespace(
        publish_discovery=AsyncMock(),
        publish_state_batch=AsyncMock(return_value={"success": 1, "failed": 0}),
        publish_attributes=AsyncMock(),
    )
    step = SimpleNamespace(sensor_ids=["soc"], screen_package=None, screen_activity=None)
    result = env.models.FlowExecutionResult(
        flow_id="f", success=True, executed_steps=0, execution_time_ms=0
    )
    asyncio.run(ex._execute_capture_sensors(DEVICE, step, result))
    return env.new_manager().get_sensor(DEVICE, "soc")


# ---------- through the capture step ----------


def test_seat_replay(env):
    env.new_manager().create_sensor(make_sensor(env))

    f = capture(env, at("10:04"), screen("57 %", "Letzte Aktualisierung: vor 4 Minuten")).freshness
    assert f.source_time == at("09:59") and f.last_success == at("10:04")
    assert f.source_text == "Letzte Aktualisierung: vor 4 Minuten"

    # Same report, older label: a new read, not newer data
    f = capture(env, at("10:19"), screen("57 %", "Letzte Aktualisierung: vor 19 Minuten")).freshness
    assert f.source_time == at("09:59") and f.last_success == at("10:19")

    # Card gone while the label still renders: the kept value keeps its evidence
    s = capture(env, at("10:34"), screen(None, "Letzte Aktualisierung: vor 1 Minute"))
    assert s.current_value == "57" and s.freshness.capture_status == "failed"
    assert s.freshness.source_time == at("09:59")
    assert s.freshness.source_text == "Letzte Aktualisierung: vor 19 Minuten"

    # New report with the same percentage
    f = capture(env, at("10:49"), screen("57 %", "Letzte Aktualisierung: vor 3 Minuten")).freshness
    assert f.source_time == at("10:45") and f.last_success == at("10:49")


def test_coarser_label_does_not_move_the_time_back(env):
    env.new_manager().create_sensor(make_sensor(env))
    capture(env, at("10:04"), screen("57 %", "Letzte Aktualisierung: vor 4 Minuten"))
    f = capture(env, at("11:05"), screen("57 %", "Letzte Aktualisierung: vor 1 Stunde")).freshness
    assert f.source_time == at("09:59")  # not 09:05


def test_provably_older_label_is_not_shown_as_newer(env):
    env.new_manager().create_sensor(make_sensor(env))
    capture(env, at("10:04"), screen("60 %", "Letzte Aktualisierung: vor 4 Minuten"))
    f = capture(env, at("10:10"), screen("57 %", "Letzte Aktualisierung: vor 30 Minuten")).freshness
    assert f.source_time == at("09:39")


@pytest.mark.parametrize(
    "label, text",
    [("Letzte Aktualisierung: gestern", "Letzte Aktualisierung: gestern"), (None, None)],
    ids=["not understood", "not on screen"],
)
def test_unknown_time_is_null_and_keeps_the_raw_text(env, label, text):
    env.new_manager().create_sensor(make_sensor(env))
    capture(env, at("10:04"), screen("57 %", "Letzte Aktualisierung: vor 4 Minuten"))
    s = capture(env, at("10:19"), screen("58 %", label))
    assert s.current_value == "58" and s.freshness.capture_status == "ok"
    assert s.freshness.source_time is None and s.freshness.source_text == text


def test_audi_label_in_content_desc(env):
    env.new_manager().create_sensor(make_sensor(env, "Fahrzeuginformationen wurden .+ aktualisiert"))
    ui = screen("57 %", desc="Fahrzeuginformationen wurden vor 3 Minuten aktualisiert")
    assert capture(env, at("10:04"), ui).freshness.source_time == at("10:00")


LABEL = "Letzte Aktualisierung: "


@pytest.mark.parametrize(
    "texts, known",
    [
        ([LABEL + "vor 4 Minuten", LABEL + "vor 9 Minuten"], False),
        ([LABEL + "vor 4 Minuten", LABEL + "gestern"], False),  # second car
        ([LABEL + "vor 4 Minuten", "vor 4 Minuten"], True),  # repeated by a parent
        ([LABEL, LABEL + "vor 4 Minuten"], True),  # a caption on its own
        ([LABEL.strip() + "\n\u00a0vor 4 Minuten"], True),
    ],
)
def test_every_matching_label_must_state_the_same_age(env, texts, known):
    ui = [{"text": t} for t in texts]
    text, window = env.source_time.find_label(ui, "(?:Letzte Aktualisierung:.*|vor .*)")
    assert text and (window is not None) is known


def test_group_isolates_the_age_from_unknown_words(env):
    ui = [{"text": "Mein Auto vor 4 Minuten"}]
    assert env.source_time.find_label(ui, "Mein Auto .*")[1] is None
    text, window = env.source_time.find_label(ui, "Mein Auto (vor .*)")
    assert text == "Mein Auto vor 4 Minuten" and window is not None


@pytest.mark.parametrize("pattern, fresh", [(SEAT, True), (None, False)])
def test_flow_counts_from_a_dump_it_took_itself(env, pattern, fresh):
    env.new_manager().create_sensor(make_sensor(env, pattern))
    clock = [at("10:04")]

    async def dump(_device, force_refresh=False, bounds_only=False):
        assert (force_refresh, bounds_only) == (fresh, False)
        clock[0] = at("10:05")  # a slow dump
        return screen("57 %", LABEL + "vor 4 Minuten")

    f = capture(env, lambda: clock[0], dump).freshness
    assert f.last_success == at("10:05")
    assert f.source_time == (at("09:59") if fresh else None)


@pytest.mark.parametrize("pattern, full", [(SEAT, True), (None, False)])
def test_updater_takes_a_full_fresh_dump_only_for_labels(env, pattern, full):
    updater = object.__new__(env.updater.SensorUpdater)
    updater.adb_bridge = SimpleNamespace(
        capture_screenshot=AsyncMock(return_value=b"x"),
        get_ui_elements=AsyncMock(return_value=[]),
    )
    updater.sensor_manager = SimpleNamespace(
        get_all_sensors=lambda _d: [make_sensor(env, pattern)]
    )
    updater._paused_devices = set()
    updater._device_has_enabled_flows = lambda _d: False
    updater._update_sensor = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(updater._device_update_loop(DEVICE))
    updater.adb_bridge.get_ui_elements.assert_awaited_once_with(
        DEVICE, force_refresh=full, bounds_only=not full
    )
    assert updater._update_sensor.await_args.args[3] is not None


@pytest.mark.parametrize("track, pattern", [(True, None), (False, SEAT)])
def test_without_opt_in_nothing_is_derived(env, track, pattern):
    env.new_manager().create_sensor(make_sensor(env, pattern, track))
    s = capture(env, at("10:04"), screen("57 %", "Letzte Aktualisierung: vor 4 Minuten"))
    assert s.current_value == "57"
    assert s.freshness is None if not track else s.freshness.source_time is None


def test_time_supplied_by_a_reader_survives_without_a_pattern(env):
    manager = env.new_manager()
    sensor = make_sensor(env, None)
    env.freshness.record_success(sensor, now=at("10:04"), source_time=at("10:00"))
    manager.create_sensor(sensor)
    f = capture(env, at("10:19"), screen("57 %", "Letzte Aktualisierung: vor 2 Minuten")).freshness
    assert f.source_time == at("10:00")


# ---------- older updater, config and editor ----------


def test_updater_counts_from_the_snapshot_time(env):
    sensor = make_sensor(env)
    updater = object.__new__(env.updater.SensorUpdater)
    updater.sensor_manager = SimpleNamespace(update_sensor=lambda _s: None)
    updater.text_extractor = env.extractor
    updater.mqtt_manager = SimpleNamespace(publish_sensor_update=AsyncMock())
    env.monkeypatch.setattr(env.freshness, "utcnow", lambda: at("10:05"))
    ui = screen("57 %", "Letzte Aktualisierung: vor 4 Minuten")
    asyncio.run(updater._update_sensor(sensor, b"", ui, at("10:04")))
    attributes = updater.mqtt_manager.publish_sensor_update.await_args.args[2]
    assert attributes["source_time"] == at("09:59").isoformat()
    assert attributes["source_text"] == "Letzte Aktualisierung: vor 4 Minuten"


def test_pattern_validation(env):
    with pytest.raises(ValueError):
        make_sensor(env, "[")
    assert make_sensor(env, "  ").source_time_pattern is None


def edited(env, stored, **sent):
    body = stored.model_dump(mode="json", exclude={"freshness", "source_time_pattern"})
    incoming = env.sensor_models.SensorDefinition(**{**body, **sent})
    env.freshness.carry_over_state(incoming, stored)
    return incoming


def test_edit_keeps_the_pattern_and_drops_evidence_when_it_changes(env):
    env.new_manager().create_sensor(make_sensor(env))
    stored = capture(env, at("10:04"), screen("57 %", "Letzte Aktualisierung: vor 4 Minuten"))

    same = edited(env, stored)
    assert same.source_time_pattern == SEAT
    assert same.freshness.source_time == at("09:59")

    cleared = edited(env, stored, source_time_pattern=None)
    assert cleared.source_time_pattern is None
    assert cleared.freshness.source_time is None and cleared.freshness.source_text is None
    assert cleared.freshness.last_success == at("10:04")
