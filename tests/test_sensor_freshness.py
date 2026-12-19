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


@pytest.fixture
def env(monkeypatch, tmp_path):
    backend = Path(__file__).resolve().parents[1] / "backend"
    monkeypatch.syspath_prepend(str(backend))
    package = ModuleType("_freshness_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with patch.dict(sys.modules, {package.__name__: package}):
        executor = importlib.import_module(f"{package.__name__}.flow_executor")
        models = importlib.import_module(f"{package.__name__}.flow_models")
        freshness = importlib.import_module("core.sensors.freshness")
        sensor_models = importlib.import_module("core.sensors.sensor_models")
        sensor_manager = importlib.import_module("core.sensors.sensor_manager")
        publish = importlib.import_module("services.sensor_publish")
        yield SimpleNamespace(
            executor=executor,
            models=models,
            freshness=freshness,
            sensor_models=sensor_models,
            publish=publish,
            data_dir=tmp_path,
            new_manager=lambda: sensor_manager.SensorManager(str(tmp_path)),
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
    ex.text_extractor = SimpleNamespace(
        extract=lambda text, _rule: text.split()[0] if text.strip() else ""
    )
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


def test_fallback_is_published_but_not_a_successful_read(env):
    manager = env.new_manager()
    sensor = make_sensor(env)
    sensor.extraction_rule.fallback_value = "unknown"
    manager.create_sensor(sensor)
    capture(env, at("10:04"), {"soc": "57 %"})
    run = capture(env, at("10:19"), {"soc": ""})
    assert run.published == {"soc": "unknown"}  # unchanged behaviour
    s = load(env)
    assert s.freshness.capture_status == "failed"
    assert s.freshness.failure_reason == "fallback_used"
    assert s.freshness.last_success == at("10:04")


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
