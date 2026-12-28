"""Opt-in freshness metadata per sensor (issue #26).

Replays the reporter's SEAT example through the real capture step, with sensors
saved by the real SensorManager so a "restart" is a fresh load from disk:

  10:04 read 57 %  -> ok
  10:19 read 57 %  -> ok, last_success moves, source_time does not
  10:34 card gone  -> failed, 57 % and its timestamps kept
  restart          -> everything above survives
  10:49 read 57 % with a newer source time -> both timestamps advance
"""

import asyncio
import importlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

DEVICE = "192.0.2.10:5555"


def at(hhmm):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 1, 15, h, m, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def modules():
    """Loaded once per file: reloading native libraries for every test is slow
    and can crash Python on Windows."""
    backend = Path(__file__).resolve().parents[1] / "backend"
    package = ModuleType("_freshness_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with pytest.MonkeyPatch.context() as mp, patch.dict(
        sys.modules, {package.__name__: package}
    ):
        mp.syspath_prepend(str(backend))
        executor = importlib.import_module(f"{package.__name__}.flow_executor")
        models = importlib.import_module(f"{package.__name__}.flow_models")
        freshness = importlib.import_module("core.sensors.freshness")
        sensor_models = importlib.import_module("core.sensors.sensor_models")
        sensor_manager = importlib.import_module("core.sensors.sensor_manager")
        publish = importlib.import_module("services.sensor_publish")
        extractor = importlib.import_module("core.sensors.text_extractor")
        yield dict(
            executor=executor,
            models=models,
            freshness=freshness,
            sensor_models=sensor_models,
            publish=publish,
            extractor=extractor.TextExtractor(),
            sensor_manager=sensor_manager,
        )


@pytest.fixture
def env(modules, monkeypatch, tmp_path):
    return SimpleNamespace(
        **modules,
        data_dir=tmp_path,
        new_manager=lambda: modules["sensor_manager"].SensorManager(str(tmp_path)),
        monkeypatch=monkeypatch,
    )


def make_sensor(env, sensor_id="soc", track=True):
    m = env.sensor_models
    return m.SensorDefinition(
        sensor_id=sensor_id,
        device_id=DEVICE,
        friendly_name=sensor_id,
        source=m.SensorSource(source_type="element", element_text="57 %"),
        extraction_rule=m.TextExtractionRule(method="numeric"),
        update_interval_seconds=60,
        track_freshness=track,
    )


def png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buf, format="PNG")
    return buf.getvalue()


def capture(env, when, texts, manager=None, screenshot=True):
    """texts: sensor_id -> element text, or None when the element is missing."""
    manager = manager or env.new_manager()
    env.monkeypatch.setattr(env.freshness, "utcnow", lambda: when)
    order = iter(list(texts))

    def find_element(**_kwargs):
        text = texts[next(order)]
        if text is None:
            return SimpleNamespace(found=False, message="card not rendered")
        return SimpleNamespace(
            found=True,
            method="stored_bounds",
            confidence=1.0,
            bounds=None,
            message="",
            element={"text": text},
        )

    ex = object.__new__(env.executor.FlowExecutor)
    ex._session_captured_sensors = {}
    ex.adb_bridge = SimpleNamespace(
        get_current_activity=AsyncMock(return_value="com.app/.Main"),
        capture_screenshot=AsyncMock(return_value=png_bytes() if screenshot else None),
        get_ui_elements=AsyncMock(return_value=[]),
        devices={},
    )
    ex.sensor_manager = manager
    ex.element_finder = SimpleNamespace(find_element=find_element)
    ex.text_extractor = env.extractor
    ex.mqtt_manager = SimpleNamespace(
        publish_discovery=AsyncMock(),
        publish_state_batch=AsyncMock(
            side_effect=lambda updates: {"success": len(updates), "failed": 0}
        ),
        publish_attributes=AsyncMock(return_value=True),
    )
    step = SimpleNamespace(
        sensor_ids=list(texts), screen_package=None, screen_activity=None
    )
    result = env.models.FlowExecutionResult(
        flow_id="flow", success=True, executed_steps=0, execution_time_ms=0
    )
    ok = asyncio.run(ex._execute_capture_sensors(DEVICE, step, result))
    published = {
        s.sensor_id: v
        for call in ex.mqtt_manager.publish_state_batch.await_args_list
        for s, v in call.args[0]
    }
    return SimpleNamespace(ok=ok, published=published, mqtt=ex.mqtt_manager)


def load(env, sensor_id="soc"):
    """Fresh SensorManager each time, so every read is a restart from disk."""
    return env.new_manager().get_sensor(DEVICE, sensor_id)


def supply_source_time(env, when, source_time, value="57"):
    """What a reader does when it has evidence from the app."""
    manager = env.new_manager()
    sensor = manager.get_sensor(DEVICE, "soc")
    env.freshness.record_success(sensor, now=when, source_time=source_time)
    sensor.current_value = value
    sensor.last_updated = when
    manager.update_sensor(sensor)


def test_seat_replay_with_restart(env):
    env.new_manager().create_sensor(make_sensor(env))

    # 10:04: read 57 %, the reader knows the car reported at about 10:00
    run = capture(env, at("10:04"), {"soc": "57 %"})
    assert run.ok and run.published == {"soc": "57"}
    supply_source_time(env, at("10:04"), at("10:00"))
    f = load(env).freshness
    assert (f.capture_status, f.last_success, f.source_time) == ("ok", at("10:04"), at("10:00"))

    # 10:19: same value read again. last_success moves, source_time does not.
    run = capture(env, at("10:19"), {"soc": "57 %"})
    assert run.ok
    s = load(env)
    assert s.freshness.last_attempt == at("10:19")
    assert s.freshness.last_success == at("10:19")
    assert s.freshness.source_time == at("10:00")

    # 10:34: card does not render. Keep 57 % and both timestamps, mark failed.
    run = capture(env, at("10:34"), {"soc": None})
    assert run.ok is False
    assert run.published == {}
    s = load(env)  # also proves the failure was saved to disk
    assert s.current_value == "57"
    assert s.last_updated == at("10:19")
    assert s.freshness.last_attempt == at("10:34")
    assert s.freshness.last_success == at("10:19")
    assert s.freshness.source_time == at("10:00")
    assert s.freshness.capture_status == "failed"
    assert s.freshness.failure_reason == "element_not_found"
    assert s.freshness.consecutive_failures == 1
    attrs = run.mqtt.publish_attributes.await_args.args[1]
    assert attrs["capture_status"] == "failed"
    assert attrs["last_success"] == at("10:19").isoformat()
    assert attrs["last_updated"] == at("10:19").isoformat()

    # Restart: a fresh manager reading the file. Nothing looks newer.
    s = load(env)
    assert s.freshness.capture_status == "failed"
    assert s.freshness.last_success == at("10:19")
    assert s.freshness.source_time == at("10:00")
    attrs = env.publish.sensor_attributes(s)
    assert attrs["last_updated"] == at("10:19").isoformat()
    assert attrs["source_time"] == at("10:00").isoformat()

    # 10:49: same 57 % but the car reported again at 10:45. Both advance.
    run = capture(env, at("10:49"), {"soc": "57 %"})
    assert run.ok
    supply_source_time(env, at("10:49"), at("10:45"))
    s = load(env)
    assert s.freshness.last_success == at("10:49")
    assert s.freshness.source_time == at("10:45")
    assert s.freshness.capture_status == "ok"
    assert s.freshness.failure_reason is None
    assert s.freshness.consecutive_failures == 0


def test_first_failure_without_history_leaves_value_unknown(env):
    env.new_manager().create_sensor(make_sensor(env))
    run = capture(env, at("10:34"), {"soc": None})
    assert run.ok is False and run.published == {}
    s = load(env)
    assert s.current_value is None and s.last_updated is None
    assert s.freshness.capture_status == "failed"
    assert s.freshness.last_success is None
    assert s.freshness.source_time is None


def test_consecutive_failures_count_and_reset(env):
    env.new_manager().create_sensor(make_sensor(env))
    capture(env, at("10:00"), {"soc": "57 %"})
    capture(env, at("10:15"), {"soc": None})
    capture(env, at("10:30"), {"soc": "  "})
    s = load(env)
    assert s.freshness.consecutive_failures == 2
    assert s.freshness.failure_reason == "empty_value"
    capture(env, at("10:45"), {"soc": "58 %"})
    assert load(env).freshness.consecutive_failures == 0


def test_one_failed_field_does_not_touch_another(env):
    manager = env.new_manager()
    manager.create_sensor(make_sensor(env, "soc"))
    manager.create_sensor(make_sensor(env, "range"))
    run = capture(env, at("10:04"), {"soc": "57 %", "range": None})
    assert run.published == {"soc": "57"}
    assert load(env, "soc").freshness.capture_status == "ok"
    assert load(env, "range").freshness.capture_status == "failed"


def test_screenshot_failure_marks_every_tracked_sensor(env):
    env.new_manager().create_sensor(make_sensor(env))
    capture(env, at("10:00"), {"soc": "57 %"})
    run = capture(env, at("10:15"), {"soc": "57 %"}, screenshot=False)
    assert run.ok is False
    s = load(env)
    assert s.freshness.capture_status == "failed"
    assert s.freshness.failure_reason == "screenshot_failed"
    assert s.freshness.last_success == at("10:00")


def test_sensor_not_opted_in_keeps_old_behaviour(env):
    env.new_manager().create_sensor(make_sensor(env, track=False))
    capture(env, at("10:04"), {"soc": "57 %"})
    run = capture(env, at("10:34"), {"soc": None})
    s = load(env)
    assert s.freshness is None
    assert s.current_value == "57"
    run.mqtt.publish_attributes.assert_not_awaited()
    assert set(env.publish.sensor_attributes(s)) == {
        "last_updated",
        "source_element",
        "extraction_method",
        "device_id",
    }


def test_old_sensor_file_without_fields_still_loads(env):
    m = env.sensor_models
    data = make_sensor(env).model_dump(mode="json")
    data.pop("track_freshness")
    data.pop("freshness")
    s = m.SensorDefinition(**data)
    assert s.track_freshness is False and s.freshness is None


def test_editor_update_without_state_fields_keeps_them(env):
    """The sensor editor PUTs a sensor without capture-owned fields (#26)."""
    manager = env.new_manager()
    manager.create_sensor(make_sensor(env))
    capture(env, at("10:04"), {"soc": "57 %"}, manager=manager)
    capture(env, at("10:34"), {"soc": None}, manager=manager)

    stored = manager.get_sensor(DEVICE, "soc")
    body = stored.model_dump(
        mode="json",
        exclude={"current_value", "last_updated", "freshness", "track_freshness"},
    )
    body["friendly_name"] = "Battery"
    incoming = env.sensor_models.SensorDefinition(**body)
    env.freshness.carry_over_state(incoming, stored)
    manager.update_sensor(incoming)

    s = load(env)
    assert s.friendly_name == "Battery"
    # Value and last_updated are not carried over (an edit forces a fresh
    # capture, as before); the freshness history is.
    assert s.current_value is None and s.last_updated is None
    assert s.track_freshness is True
    assert s.freshness.capture_status == "failed"
    assert s.freshness.last_success == at("10:04")


def test_editor_can_switch_tracking_off(env):
    manager = env.new_manager()
    manager.create_sensor(make_sensor(env))
    stored = manager.get_sensor(DEVICE, "soc")
    body = stored.model_dump(mode="json", exclude={"freshness"})
    body["track_freshness"] = False
    incoming = env.sensor_models.SensorDefinition(**body)
    env.freshness.carry_over_state(incoming, stored)
    assert incoming.track_freshness is False


@pytest.mark.parametrize("text", ["", "%"], ids=["no text", "unit only"])
def test_tracked_fallback_is_a_failed_read_and_not_published(env, text):
    sensor = make_sensor(env)
    sensor.extraction_rule.fallback_value = "0"
    env.new_manager().create_sensor(sensor)
    capture(env, at("10:04"), {"soc": "57 %"})
    run = capture(env, at("10:19"), {"soc": text})
    assert run.ok is False  # nothing captured, same as an empty read
    assert run.published == {}
    s = load(env)
    assert s.current_value == "57" and s.last_updated == at("10:04")
    assert s.freshness.capture_status == "failed"
    assert s.freshness.failure_reason == "fallback_used"
    assert s.freshness.last_success == at("10:04")
    assert s.freshness.confirmed_value == "57"
    assert s.freshness.consecutive_failures == 1


def test_real_zero_equal_to_the_fallback_is_a_successful_read(env):
    sensor = make_sensor(env)
    sensor.extraction_rule.fallback_value = "0"
    env.new_manager().create_sensor(sensor)
    run = capture(env, at("10:04"), {"soc": "0 %"})
    assert run.published == {"soc": "0"}
    f = load(env).freshness
    assert (f.capture_status, f.confirmed_value) == ("ok", "0")


@pytest.mark.parametrize("text", ["", "%"], ids=["no text", "unit only"])
def test_untracked_fallback_is_still_published(env, text):
    sensor = make_sensor(env, track=False)
    sensor.extraction_rule.fallback_value = "0"
    env.new_manager().create_sensor(sensor)
    run = capture(env, at("10:04"), {"soc": text})
    assert run.ok and run.published == {"soc": "0"}
    assert load(env).current_value == "0"


def test_late_error_does_not_relabel_handled_sensors(env):
    manager = env.new_manager()
    manager.create_sensor(make_sensor(env, "soc"))
    manager.create_sensor(make_sensor(env, "range"))
    capture(env, at("10:00"), {"soc": "57 %", "range": "135 km"})

    # Saving the good "soc" read fails after "range" was already recorded as
    # failed. The step's error handler must not count "range" a second time.
    real_update = manager.update_sensor

    def flaky_update(sensor):
        if sensor.sensor_id == "soc" and sensor.current_value == "58":
            raise RuntimeError("disk full")
        return real_update(sensor)

    manager.update_sensor = flaky_update
    run = capture(env, at("10:15"), {"soc": "58 %", "range": None}, manager=manager)
    assert run.ok is False
    r = load(env, "range")
    assert r.freshness.consecutive_failures == 1
    assert r.freshness.failure_reason == "element_not_found"


# ---------- extractor reports the fallback ----------


@pytest.mark.parametrize(
    "text, rule, expected",
    [
        ("%", {"method": "numeric", "fallback_value": "0"}, ("0", True)),
        ("0", {"method": "numeric", "fallback_value": "0"}, ("0", False)),
        ("%", {"method": "numeric"}, (None, False)),
        ("", {"method": "exact", "fallback_value": "x"}, ("x", True)),
        ("ab", {"method": "regex", "regex_pattern": "[", "fallback_value": "x"}, ("x", True)),
        ("ab", {"pipeline": [{"method": "numeric"}], "fallback_value": "x"}, ("x", True)),
        ("a 5", {"pipeline": [{"method": "numeric"}], "fallback_value": "5"}, ("5", False)),
        ("ab", {"pipeline": [{"method": "nope"}], "fallback_value": "x"}, ("x", True)),
    ],
)
def test_extractor_says_when_it_used_the_fallback(env, text, rule, expected):
    rule = env.sensor_models.TextExtractionRule(**{"method": "exact", **rule})
    assert tuple(env.extractor.extract_outcome(text, rule)) == expected
    assert env.extractor.extract(text, rule) == expected[0]


# ---------- older updater ----------


def run_updater(env, sensor, text):
    updater_module = importlib.import_module("core.sensors.sensor_updater")
    updater = object.__new__(updater_module.SensorUpdater)
    updater.sensor_manager = SimpleNamespace(update_sensor=lambda _s: None)
    updater.text_extractor = env.extractor
    updater.mqtt_manager = SimpleNamespace(
        publish_sensor_update=AsyncMock(), publish_attributes=AsyncMock()
    )
    elements = [] if text is None else [{"resource_id": "id/soc", "text": text}]
    asyncio.run(updater._update_sensor(sensor, b"", elements))
    return updater.mqtt_manager


@pytest.mark.parametrize("text", [None, "", "%"], ids=["missing", "no text", "unit only"])
@pytest.mark.parametrize("track", [True, False])
def test_updater_fallback(env, text, track):
    sensor = make_sensor(env, track=track)
    sensor.source.element_resource_id = "id/soc"
    sensor.extraction_rule.fallback_value = "0"
    run_updater(env, sensor, "57 %")
    mqtt = run_updater(env, sensor, text)
    if track:
        mqtt.publish_sensor_update.assert_not_awaited()
        assert sensor.current_value == "57"
        assert sensor.freshness.failure_reason == "fallback_used"
        assert sensor.freshness.confirmed_value == "57"
    else:
        assert mqtt.publish_sensor_update.await_args.args[1] == "0"
        assert sensor.current_value == "0" and sensor.freshness is None


# ---------- confirmed_value matches the state topic ----------


def real_mqtt_manager(env):
    """The real MQTTManager publishing to a mock client."""
    mm = importlib.import_module("core.mqtt.mqtt_manager")
    env.monkeypatch.setattr(mm, "IS_WINDOWS", False)
    manager = object.__new__(mm.MQTTManager)
    manager._connected = True
    manager.client = SimpleNamespace(publish=AsyncMock())
    manager._get_state_topic = lambda _s: "state"
    manager._get_attributes_topic = lambda _s: "attributes"
    return manager


def publish_for_real(env, sensor, value):
    """Run the real publish_state_batch and return [(kind, payload), ...]."""
    manager = real_mqtt_manager(env)
    asyncio.run(manager.publish_state_batch([(sensor, value)]))
    return [
        (c.args[0], json.loads(c.args[1]) if c.args[0] == "attributes" else c.args[1])
        for c in manager.client.publish.await_args_list
    ]


@pytest.mark.parametrize(
    "sensor_type, value, payload",
    [("sensor", "61", "61"), ("binary_sensor", "yes", "ON"), ("binary_sensor", "0", "OFF")],
)
def test_confirmed_value_equals_published_state(env, sensor_type, value, payload):
    sensor = make_sensor(env)
    sensor.sensor_type = sensor_type
    env.freshness.record_success(sensor, now=at("10:04"), value=value)
    messages = dict(publish_for_real(env, sensor, value))
    assert messages["state"] == payload
    assert messages["attributes"]["confirmed_value"] == payload

    # The single-sensor publish (startup, API, older updater) sends the same
    manager = real_mqtt_manager(env)
    assert asyncio.run(manager.publish_state(sensor, value))
    assert manager.client.publish.await_args.args[:2] == ("state", payload)


@pytest.mark.parametrize("flip", [False, True], ids=["state first", "attributes first"])
def test_consumer_holds_the_old_value_until_state_and_attributes_agree(env, flip):
    """The reporter's case: 60 is accepted, then 61 arrives on two topics."""
    sensor = make_sensor(env)
    env.freshness.record_success(sensor, now=at("10:04"), value="60")
    seen = dict(publish_for_real(env, sensor, "60"))

    def accepted():
        a = seen["attributes"]
        if a["capture_status"] == "ok" and a["confirmed_value"] == seen["state"]:
            return seen["state"]
        return None  # a consumer keeps what it had

    assert accepted() == "60"
    env.freshness.record_success(sensor, now=at("10:19"), value="61")
    messages = publish_for_real(env, sensor, "61")
    for step, (topic, payload) in enumerate(messages[::-1] if flip else messages):
        seen[topic] = payload
        assert accepted() == (None if step == 0 else "61")

    env.freshness.record_failure(sensor, "element_not_found", now=at("10:34"))
    attributes = env.publish.sensor_attributes(sensor)
    assert attributes["confirmed_value"] == "61"
    assert attributes["capture_status"] == "failed"


def test_untracked_sensor_has_no_confirmed_value(env):
    sensor = make_sensor(env, track=False)
    env.freshness.record_success(sensor, now=at("10:04"), value="60")
    assert "confirmed_value" not in dict(publish_for_real(env, sensor, "60"))["attributes"]
