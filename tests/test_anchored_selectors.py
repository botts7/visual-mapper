"""Anchored value selector and multi-element validate_screen (issue #27).

Uses the shape of the reporter's synthetic SEAT fixture: the battery card holds
"Laden", "Lädt", "57", "%", "135", "km"; a weekly card holds "999", "km".
Numbers and units are separate sibling nodes.
"""

import asyncio
import importlib
import io
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from PIL import Image


def node(path, text="", **extra):
    parts = path.split("/")
    return {
        "text": text,
        "content_desc": extra.pop("content_desc", ""),
        "class": extra.pop("cls", "android.widget.TextView"),
        "resource_id": "",
        "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
        "path": path,
        "parent_path": "/".join(parts[:-1]) if len(parts) > 1 else None,
        "sibling_index": int(parts[-1]),
        **extra,
    }


def seat_overview(range_in_card=True):
    battery = [
        node("0/1/0", "Laden"),
        node("0/1/1", "Lädt"),
        node("0/1/2", "57"),
        node("0/1/3", "%"),
    ]
    if range_in_card:
        battery += [node("0/1/4", "135"), node("0/1/5", "km")]
    return [
        node("0", cls="android.widget.FrameLayout"),
        node("0/0", "Letzte Aktualisierung: vor 4 Minuten"),
        node("0/1", cls="android.view.ViewGroup"),
        *battery,
        node("0/2", cls="android.view.ViewGroup"),
        node("0/2/0", "999"),
        node("0/2/1", "km"),
        node("0/3", cls="android.view.ViewGroup"),
        node("0/3/0", "Gesamtfahrstrecke"),
        node("0/3/1", "12 345 km"),
    ]


@pytest.fixture(scope="module")
def vm():
    backend = Path(__file__).resolve().parents[1] / "backend"
    package = ModuleType("_anchored_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with pytest.MonkeyPatch.context() as mp, patch.dict(
        sys.modules, {package.__name__: package}
    ):
        mp.syspath_prepend(str(backend))
        yield SimpleNamespace(
            executor=importlib.import_module(f"{package.__name__}.flow_executor"),
            models=importlib.import_module(f"{package.__name__}.flow_models"),
            sel=importlib.import_module("utils.anchored_selector"),
            sensors=importlib.import_module("core.sensors.sensor_models"),
            extractor=importlib.import_module("core.sensors.text_extractor"),
            finder=importlib.import_module("utils.element_finder"),
        )


# ---------- selector ----------


def resolve(vm, ui, **kwargs):
    return vm.sel.resolve(ui, vm.sel.AnchoredSelector(**kwargs))


def test_range_is_read_inside_the_charging_card(vm):
    r = resolve(vm, seat_overview(), anchor_text="Laden", before_text="km")
    assert r.found and r.text == "135"  # not the weekly 999


def test_battery_percentage_from_same_card(vm):
    r = resolve(vm, seat_overview(), anchor_text="Laden", before_text="%")
    assert r.text == "57"


def test_range_missing_from_card_fails_instead_of_using_weekly(vm):
    r = resolve(vm, seat_overview(range_in_card=False), anchor_text="Laden", before_text="km")
    assert not r.found and r.error == "marker_not_found"


def test_value_after_a_label(vm):
    r = resolve(vm, seat_overview(), anchor_text="Gesamtfahrstrecke", after_text="Gesamtfahrstrecke")
    assert r.text == "12 345 km"


def test_no_anchor(vm):
    r = resolve(vm, seat_overview(), anchor_text="Klimatisierung", before_text="km")
    assert r.error == "anchor_not_found"


def test_two_matching_cards_is_ambiguous(vm):
    ui = seat_overview() + [
        node("0/4", cls="android.view.ViewGroup"),
        node("0/4/0", "Laden"),
        node("0/4/1", "80"),
        node("0/4/2", "km"),
    ]
    r = resolve(vm, ui, anchor_text="Laden", before_text="km")
    assert r.error == "ambiguous"


def test_marker_with_nothing_before_it(vm):
    ui = [node("0"), node("0/0", "km"), node("0/1", "Laden")]
    r = resolve(vm, ui, anchor_text="Laden", before_text="km")
    assert r.error == "value_not_found"


def test_content_desc_counts_as_text(vm):
    ui = [node("0"), node("0/0", content_desc="Ladestand"), node("0/1", content_desc="64 %")]
    r = resolve(vm, ui, anchor_text="Ladestand", after_text="Ladestand")
    assert r.text == "64 %"


def test_contains_anchor_and_levels_up(vm):
    ui = [
        node("0"),
        node("0/0"),  # card
        node("0/0/0"),  # header row
        node("0/0/0/0", "Laden aktiv"),
        node("0/0/1"),  # value row
        node("0/0/1/0", "135"),
        node("0/0/1/1", "km"),
    ]
    assert resolve(vm, ui, anchor_text="Laden", before_text="km").error == "anchor_not_found"
    # Parent of the anchor is only the header row
    assert resolve(vm, ui, anchor_text="Laden aktiv", before_text="km").error == "marker_not_found"
    r = resolve(vm, ui, anchor_text="laden", anchor_match="contains", levels_up=2, before_text="km")
    assert r.text == "135"


def test_selector_needs_exactly_one_marker(vm):
    with pytest.raises(ValueError):
        vm.sel.AnchoredSelector(anchor_text="Laden")
    with pytest.raises(ValueError):
        vm.sel.AnchoredSelector(anchor_text="Laden", before_text="km", after_text="x")


# ---------- capture step: per-field results ----------


def png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buf, format="PNG")
    return buf.getvalue()


def sensor(vm, sensor_id, marker):
    m = vm.sensors
    return m.SensorDefinition(
        sensor_id=sensor_id,
        device_id="192.0.2.10:5555",
        friendly_name=sensor_id,
        source=m.SensorSource(
            anchored={"anchor_text": "Laden", "before_text": marker}
        ),
        extraction_rule=m.TextExtractionRule(method="exact"),
    )


def capture(vm, sensors, ui):
    by_id = {s.sensor_id: s for s in sensors}
    ex = object.__new__(vm.executor.FlowExecutor)
    ex._session_captured_sensors = {}
    ex.adb_bridge = SimpleNamespace(
        get_current_activity=AsyncMock(return_value="com.app/.Main"),
        capture_screenshot=AsyncMock(return_value=png_bytes()),
        get_ui_elements=AsyncMock(return_value=ui),
        devices={},
    )
    ex.sensor_manager = SimpleNamespace(
        get_sensor=lambda _d, sid: by_id.get(sid), update_sensor=Mock()
    )
    ex.element_finder = SimpleNamespace(
        find_element=Mock(side_effect=AssertionError("anchored sensors skip the finder"))
    )
    ex.text_extractor = vm.extractor.TextExtractor()
    ex.mqtt_manager = SimpleNamespace(
        publish_discovery=AsyncMock(),
        publish_state_batch=AsyncMock(
            side_effect=lambda u: {"success": len(u), "failed": 0}
        ),
    )
    step = SimpleNamespace(
        sensor_ids=[s.sensor_id for s in sensors], screen_package=None, screen_activity=None
    )
    result = vm.models.FlowExecutionResult(
        flow_id="f", success=True, executed_steps=0, execution_time_ms=0
    )
    ok = asyncio.run(ex._execute_capture_sensors("192.0.2.10:5555", step, result))
    return ok, dict(result.captured_sensors)


def test_capture_reads_both_fields_from_one_snapshot(vm):
    ok, captured = capture(vm, [sensor(vm, "soc", "%"), sensor(vm, "range", "km")], seat_overview())
    assert ok and captured == {"soc": "57", "range": "135"}


def test_missing_range_fails_alone_battery_still_succeeds(vm):
    soc, rng = sensor(vm, "soc", "%"), sensor(vm, "range", "km")
    rng.current_value = "130"
    ok, captured = capture(vm, [soc, rng], seat_overview(range_in_card=False))
    assert ok is True
    assert captured == {"soc": "57"}
    assert rng.current_value == "130"  # last good value untouched



def test_anchored_miss_records_freshness_on_that_sensor_only(vm):
    """#26 + #27 together: an anchored miss is a failed read for that sensor;
    the other field from the same snapshot records a success."""
    soc, rng = sensor(vm, "soc", "%"), sensor(vm, "range", "km")
    soc.track_freshness = rng.track_freshness = True
    rng.current_value = "130"
    with patch.object(
        vm.executor.FlowExecutor, "_persist_failed_read", AsyncMock()
    ) as persisted:
        ok, captured = capture(vm, [soc, rng], seat_overview(range_in_card=False))
    assert ok is True and captured == {"soc": "57"}
    assert rng.current_value == "130"
    assert rng.freshness.capture_status == "failed"
    assert rng.freshness.failure_reason == "element_not_found"
    assert rng.freshness.consecutive_failures == 1
    assert rng.freshness.last_success is None
    assert soc.freshness.capture_status == "ok"
    assert soc.freshness.consecutive_failures == 0
    assert soc.freshness.last_success is not None
    persisted.assert_awaited_once()

# ---------- validate_screen with several required elements ----------


def validate(vm, ui, **step_fields):
    ex = object.__new__(vm.executor.FlowExecutor)
    ex.adb_bridge = SimpleNamespace(get_ui_elements=AsyncMock(return_value=ui))
    step = vm.models.FlowStep(step_type="validate_screen", **step_fields)
    result = vm.models.FlowExecutionResult(
        flow_id="f", success=True, executed_steps=0, execution_time_ms=0
    )
    ok = asyncio.run(ex._execute_validate_screen("d", step, result))
    return ok, ex.adb_bridge.get_ui_elements.await_count


def test_all_required_elements_in_one_dump(vm):
    ok, dumps = validate(
        vm, seat_overview(), validation_elements=[{"text": "Laden"}, {"text": "Gesamtfahrstrecke"}]
    )
    assert ok is True and dumps == 1


def test_one_missing_element_fails(vm):
    ui = [e for e in seat_overview() if e["text"] != "Gesamtfahrstrecke"]
    ok, _ = validate(vm, ui, validation_elements=[{"text": "Laden"}, {"text": "Gesamtfahrstrecke"}])
    assert ok is False


def test_single_validation_element_still_works(vm):
    assert validate(vm, seat_overview(), validation_element={"text": "laden"})[0] is True
    assert validate(vm, seat_overview(), validation_element={"text": "Klima"})[0] is False


def test_single_and_list_combined(vm):
    ok, _ = validate(
        vm,
        seat_overview(),
        validation_element={"text": "Laden"},
        validation_elements=[{"text": "Klima"}],
    )
    assert ok is False


def test_anchor_repeated_on_ancestor_does_not_widen_container(vm):
    # Card row carries a merged content_desc "Laden"; battery card has no range.
    ui = [
        node("0"),
        node("0/0", cls="android.widget.ListView"),
        node("0/0/0", content_desc="Laden", cls="android.view.ViewGroup"),
        node("0/0/0/0", "Laden"),
        node("0/0/0/1", "Lädt"),
        node("0/0/0/2", "57"),
        node("0/0/0/3", "%"),
        node("0/0/1", cls="android.view.ViewGroup"),
        node("0/0/1/0", "999"),
        node("0/0/1/1", "km"),
    ]
    r = resolve(vm, ui, anchor_text="Laden", before_text="km")
    assert not r.found and r.error == "marker_not_found"
    assert resolve(vm, ui, anchor_text="Laden", before_text="%").text == "57"


def test_legacy_element_without_text_or_class_still_passes(vm):
    ok, _ = validate(vm, seat_overview(), validation_element={"resource_id": "com.app:id/x"})
    assert ok is True


# ---------- value_pattern: number node missing, unit still there ----------


def unit_only_overview():
    """The reporter's layout with the range number gone: "%" precedes "km"."""
    ui = [e for e in seat_overview() if e["path"] not in ("0/1/4", "0/1/5")]
    return ui + [node("0/1/4", "km")]


def test_unit_before_the_marker_is_rejected_by_value_pattern(vm):
    args = dict(anchor_text="Laden", before_text="km")
    assert resolve(vm, unit_only_overview(), **args).text == "%"  # without a pattern
    result = resolve(vm, unit_only_overview(), value_pattern=r"[0-9.,]+", **args)
    assert not result.found and result.error == "value_pattern_mismatch"


def test_value_pattern_must_match_the_whole_text(vm):
    args = dict(anchor_text="Laden", before_text="km")
    assert resolve(vm, seat_overview(), value_pattern=r"\d+", **args).text == "135"
    assert not resolve(vm, seat_overview(), value_pattern=r"\d", **args).found


def test_invalid_value_pattern_is_refused(vm):
    with pytest.raises(ValueError):
        vm.sel.AnchoredSelector(anchor_text="Laden", before_text="km", value_pattern="[")


def test_value_pattern_keeps_last_range_with_exact_extraction(vm):
    rng = sensor(vm, "range", "km")
    rng.source.anchored.value_pattern = r"[0-9.,]+"
    rng.track_freshness = True
    rng.current_value = "135"
    soc = sensor(vm, "soc", "%")
    with patch.object(vm.executor.FlowExecutor, "_persist_failed_read", AsyncMock()):
        ok, captured = capture(vm, [soc, rng], unit_only_overview())
    assert ok and captured == {"soc": "57"}
    assert rng.current_value == "135"
    assert rng.freshness.capture_status == "failed"
