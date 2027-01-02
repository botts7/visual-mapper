"""Bulk sensor export and import, through the real router and SensorManager.

Both endpoints called SensorManager methods and arguments that do not exist, so
they always failed. A mocked manager would accept those calls.
"""

import importlib
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[1] / "backend"
SOURCE, SOURCE_ADDRESS = "SOURCESERIAL", "10.0.0.5:5555"
TARGET, TARGET_ADDRESS = "TARGETSERIAL", "10.0.0.9:5555"
UNREADABLE = b'{"device_id": "TARGETSERIAL", "sensors": [{"sensor_id": "a"},]}'


@pytest.fixture(scope="module")
def backend():
    with pytest.MonkeyPatch.context() as mp, patch.dict(sys.modules):
        mp.syspath_prepend(str(BACKEND))
        yield SimpleNamespace(
            manager=importlib.import_module("core.sensors.sensor_manager"),
            models=importlib.import_module("core.sensors.sensor_models"),
            identity=importlib.import_module("services.device_identity"),
            routes=importlib.import_module("routes.sensors"),
        )


@pytest.fixture
def deps(backend, tmp_path):
    """Two known devices, no MQTT; the resolver singleton is this test's own"""
    resolver = backend.identity.DeviceIdentityResolver(str(tmp_path))
    resolver.register_device(SOURCE_ADDRESS, SOURCE)
    resolver.register_device(TARGET_ADDRESS, TARGET)
    with patch.object(backend.identity, "_resolver_instance", resolver):
        deps = SimpleNamespace(
            sensor_manager=backend.manager.SensorManager(data_dir=str(tmp_path)),
            adb_bridge=SimpleNamespace(
                get_device_serial=AsyncMock(side_effect=lambda i: re.sub(r"\W|_", "_", i))
            ),
            mqtt_manager=None,
        )
        with patch.object(backend.routes, "get_deps", return_value=deps):
            yield deps


@pytest.fixture
def client(backend, deps):
    app = FastAPI()
    app.include_router(backend.routes.router)
    return TestClient(app)


def entry(sensor_id, name=None, device=SOURCE, address=SOURCE_ADDRESS, **overrides):
    return {
        "sensor_id": sensor_id,
        "device_id": address,
        "stable_device_id": device,
        "friendly_name": name or f"Name {sensor_id}",
        "source": {"source_type": "element", "element_index": 1},
        "extraction_rule": {"method": "numeric"},
        **overrides,
    }


def on_target(sensor_id, name=None, **overrides):
    return entry(sensor_id, name, TARGET, TARGET_ADDRESS, **overrides)


def write(tmp_path, device, sensors):
    path = tmp_path / f"sensors_{device}.json"
    path.write_text(
        json.dumps({"device_id": device, "sensors": sensors}), encoding="utf-8"
    )
    return path


def saved(tmp_path, device=TARGET):
    path = tmp_path / f"sensors_{device}.json"
    return json.loads(path.read_text(encoding="utf-8"))["sensors"]


def do_export(client, device=SOURCE):
    response = client.get(f"/api/sensors/{device}/export")
    assert response.status_code == 200, response.text
    return response.json()


def do_import(client, sensors, device=TARGET, **options):
    response = client.post(
        f"/api/sensors/{device}/import", json={"sensors": sensors, **options}
    )
    assert response.status_code == 200, response.text
    return response.json()


def counts(result):
    return tuple(result[k] for k in ("imported", "updated", "skipped")) + (
        len(result["errors"]),
    )


REGEX = {"method": "regex", "regex_pattern": r"(\d+)%"}


# --- Export ------------------------------------------------------------------


@pytest.mark.parametrize("device", [SOURCE, SOURCE_ADDRESS])
def test_export_returns_every_sensor_without_runtime_state(client, tmp_path, device):
    write(
        tmp_path,
        SOURCE,
        [
            entry("a", current_value="42", last_updated="2026-01-01T00:00:00"),
            entry("b", extraction_rule=REGEX, enabled=False),
        ],
    )

    result = do_export(client, device)

    assert result["count"] == 2
    assert [s["sensor_id"] for s in result["sensors"]] == ["a", "b"]
    assert result["sensors"][1]["extraction_rule"]["regex_pattern"] == r"(\d+)%"
    assert result["errors"] == []
    for key in ("current_value", "last_updated", "error_message"):
        assert key not in result["sensors"][0]


def test_export_of_a_device_without_sensors_is_empty(client):
    result = do_export(client)
    assert (result["sensors"], result["count"]) == ([], 0)


def test_export_names_the_sensors_it_had_to_leave_out(client, tmp_path):
    write(tmp_path, SOURCE, [entry("a"), entry("bad", update_interval_seconds=1)])

    result = do_export(client)

    assert [s["sensor_id"] for s in result["sensors"]] == ["a"]
    assert [e["sensor"] for e in result["errors"]] == ["Name bad"]
    assert "update_interval_seconds" in result["errors"][0]["error"]


def test_a_sensor_called_export_does_not_break_single_sensor_lookup(client, tmp_path):
    write(tmp_path, SOURCE, [entry("a")])
    assert client.get(f"/api/sensors/{SOURCE}/a").json()["sensor"]["sensor_id"] == "a"
    assert client.get(f"/api/sensors/{SOURCE}/nope").status_code == 404


# --- Import into another device ----------------------------------------------


@pytest.mark.parametrize("device", [TARGET, TARGET_ADDRESS])
def test_export_imports_into_another_device(client, tmp_path, device):
    source = write(
        tmp_path,
        SOURCE,
        [entry("a", current_value="42"), entry("b", extraction_rule=REGEX)],
    )
    before = source.read_bytes()

    result = do_import(client, do_export(client)["sensors"], device)

    assert counts(result) == (2, 0, 0, 0)
    copies = saved(tmp_path)
    assert [s["friendly_name"] for s in copies] == ["Name a", "Name b"]
    assert {s["device_id"] for s in copies} == {TARGET_ADDRESS}
    assert {s["stable_device_id"] for s in copies} == {TARGET}
    assert not {s["sensor_id"] for s in copies} & {"a", "b"}
    assert len({s["sensor_id"] for s in copies}) == 2
    assert copies[0]["current_value"] is None  # Read on the other device
    assert copies[1]["extraction_rule"]["regex_pattern"] == r"(\d+)%"
    assert source.read_bytes() == before


def test_restoring_deleted_sensors_keeps_their_ids(client, tmp_path):
    """Flows refer to sensors by ID"""
    write(tmp_path, SOURCE, [entry("a"), entry("b")])
    exported = do_export(client)["sensors"]
    write(tmp_path, SOURCE, [entry("b")])

    assert counts(do_import(client, exported, SOURCE)) == (1, 0, 1, 0)

    assert sorted(s["sensor_id"] for s in saved(tmp_path, SOURCE)) == ["a", "b"]


def test_ids_of_entries_that_cannot_be_loaded_are_not_reused(client, tmp_path):
    write(tmp_path, SOURCE, [entry("bad", update_interval_seconds=1)])
    broken = tmp_path / "sensors_OTHER.json"
    broken.write_bytes(b'{"device_id": "OTHER", "sensors": [{"sensor_id": "lost"},]}')
    write(tmp_path, TARGET, [on_target("own", update_interval_seconds=1)])

    sensors = [entry("bad"), entry("lost"), entry("own"), entry("free")]
    assert counts(do_import(client, sensors)) == (4, 0, 0, 0)

    ids = [s["sensor_id"] for s in saved(tmp_path)]
    assert len(set(ids)) == 5
    assert "own" in ids and "free" in ids
    assert not {"bad", "lost"} & set(ids)


def test_same_or_missing_ids_in_one_import(client, tmp_path):
    no_id = entry("x", "Four")
    del no_id["sensor_id"]
    sensors = [entry("a", "One"), entry("a", "Two"), entry("", "Three"), no_id]

    assert counts(do_import(client, sensors)) == (4, 0, 0, 0)

    ids = [s["sensor_id"] for s in saved(tmp_path)]
    assert all(ids) and len(set(ids)) == 4


def test_unknown_offline_device_gets_no_made_up_stable_id(client, tmp_path):
    do_import(client, [entry("a")], "10.0.0.77:5555")

    copy = saved(tmp_path, "10_0_0_77_5555")[0]
    assert copy["device_id"] == "10.0.0.77:5555"
    assert copy["stable_device_id"] is None


def test_offline_device_keeps_the_stable_id_its_sensors_have(client, tmp_path):
    address = "10.0.0.77:5555"
    write(tmp_path, "10_0_0_77_5555", [entry("t", "Old", "KNOWN", address)])

    do_import(
        client, [entry("a", "Old"), entry("b")], address, overwrite_existing=True
    )

    copies = saved(tmp_path, "10_0_0_77_5555")
    assert [s["stable_device_id"] for s in copies] == ["KNOWN", "KNOWN"]


def test_stable_id_is_asked_from_a_connected_but_unknown_device(
    client, deps, tmp_path
):
    deps.adb_bridge.get_device_serial = AsyncMock(return_value="NEWSERIAL")

    do_import(client, [entry("a")], "10.0.0.77:5555")

    copy = saved(tmp_path, "10_0_0_77_5555")[0]
    assert copy["stable_device_id"] == "NEWSERIAL"


# --- One bad sensor ----------------------------------------------------------


@pytest.mark.parametrize(
    "bad, reason",
    [
        ("not a sensor", "object"),
        ({"sensor_id": "x"}, "friendly_name"),
        (entry("x", "Bad", friendly_name=None), "friendly_name"),
        (entry("x", "Bad", friendly_name="  "), "friendly_name"),
        (entry(5, "Bad"), "sensor_id"),
        (entry("x", "Bad", source=None), "source"),
        (entry("x", "Bad", update_interval_seconds=1), "update_interval_seconds"),
        (
            entry("x", "Bad", extraction_rule={"method": "regex", "regex_pattern": "("}),
            "regex",
        ),
        (
            entry("x", "Bad", device_class="battery", state_class="measurement"),
            "unit_of_measurement",
        ),
    ],
    ids=[
        "text",
        "no-name",
        "null-name",
        "blank-name",
        "numeric-id",
        "no-source",
        "interval",
        "regex",
        "no-unit",
    ],
)
def test_bad_sensor_is_reported_and_the_rest_imported(client, tmp_path, bad, reason):
    result = do_import(client, [entry("a"), bad, entry("c")])

    assert counts(result) == (2, 0, 0, 1)
    assert reason in result["errors"][0]["error"]
    assert [s["friendly_name"] for s in saved(tmp_path)] == ["Name a", "Name c"]


def test_failed_save_is_reported(client, tmp_path):
    write(tmp_path, TARGET, [on_target("t")])

    with patch("os.replace", side_effect=OSError("disk full")):
        result = do_import(client, [entry("a")])

    assert counts(result) == (0, 0, 0, 1)
    assert [s["sensor_id"] for s in saved(tmp_path)] == ["t"]


# --- Duplicate names ---------------------------------------------------------


def test_duplicates_are_skipped_by_default(client, tmp_path):
    path = write(tmp_path, TARGET, [on_target("t", "Battery")])
    before = path.read_bytes()

    result = do_import(client, [entry("a", " battery ")])

    assert counts(result) == (0, 0, 1, 0)
    assert path.read_bytes() == before


def test_duplicates_are_errors_without_skip(client, tmp_path):
    write(tmp_path, TARGET, [on_target("t", "Battery")])

    result = do_import(
        client, [entry("a", "Battery"), entry("b")], skip_duplicates=False
    )

    assert counts(result) == (1, 0, 0, 1)
    assert "uplicate" in result["errors"][0]["error"]


def test_overwrite_updates_the_sensor_in_place(client, tmp_path):
    write(
        tmp_path,
        TARGET,
        [
            on_target(
                "t", "Battery", current_value="7", created_at="2020-01-01T00:00:00"
            ),
            on_target("u", "Other"),
        ],
    )

    result = do_import(
        client,
        [entry("a", "battery", icon="mdi:new"), entry("b")],
        overwrite_existing=True,
    )

    assert counts(result) == (1, 1, 0, 0)
    sensors = saved(tmp_path)
    assert [s["sensor_id"] for s in sensors] == ["t", "u", "b"]
    assert sensors[0]["icon"] == "mdi:new"
    assert sensors[0]["device_id"] == TARGET_ADDRESS
    assert sensors[0]["stable_device_id"] == TARGET
    assert sensors[0]["current_value"] == "7"
    assert sensors[0]["created_at"] == "2020-01-01T00:00:00"
    assert sensors[1]["friendly_name"] == "Other"


def test_overwrite_with_a_bad_sensor_changes_nothing(client, tmp_path):
    path = write(tmp_path, TARGET, [on_target("t", "Battery")])
    before = path.read_bytes()
    bad = entry("a", "Battery", extraction_rule={**REGEX, "regex_pattern": "("})

    assert counts(do_import(client, [bad], overwrite_existing=True)) == (0, 0, 0, 1)

    assert path.read_bytes() == before


def test_overwrite_never_replaces_a_sensor_of_the_same_import(client, tmp_path):
    sensors = [entry("a", "Same", icon="mdi:1"), entry("b", "Same", icon="mdi:2")]

    result = do_import(client, sensors, overwrite_existing=True)

    assert counts(result) == (1, 0, 1, 0)
    assert [s["icon"] for s in saved(tmp_path)] == ["mdi:1"]


def test_overwrite_matches_same_named_sensors_by_id(client, tmp_path):
    write(tmp_path, SOURCE, [entry("a", "Same"), entry("b", "Same")])
    sensors = [entry("b", "Same", icon="mdi:b"), entry("a", "Same", icon="mdi:a")]

    result = do_import(client, sensors, SOURCE, overwrite_existing=True)

    assert counts(result) == (0, 2, 0, 0)
    icons = {s["sensor_id"]: s["icon"] for s in saved(tmp_path, SOURCE)}
    assert icons == {"a": "mdi:a", "b": "mdi:b"}


# --- Files -------------------------------------------------------------------


@pytest.mark.parametrize("overwrite", [False, True])
def test_unreadable_file_is_an_error_and_stays_untouched(client, tmp_path, overwrite):
    path = tmp_path / f"sensors_{TARGET}.json"
    path.write_bytes(UNREADABLE)

    exported = client.get(f"/api/sensors/{TARGET}/export")
    imported = client.post(
        f"/api/sensors/{TARGET}/import",
        json={"sensors": [entry("a")], "overwrite_existing": overwrite},
    )

    for response in (exported, imported):
        assert response.status_code == 500
        assert path.name in response.json()["detail"]
    assert path.read_bytes() == UNREADABLE


def test_import_keeps_an_invalid_entry_of_the_target(client, tmp_path):
    bad = on_target("bad", update_interval_seconds=1, unknown={"keep": "me"})
    write(tmp_path, TARGET, [on_target("t"), bad])

    do_import(client, [entry("a"), entry("t")], overwrite_existing=True)

    assert bad in saved(tmp_path)


# --- Home Assistant ----------------------------------------------------------


def test_imported_sensors_are_announced_over_mqtt(client, deps, tmp_path):
    deps.mqtt_manager = SimpleNamespace(
        is_connected=True,
        publish_discovery=AsyncMock(side_effect=[RuntimeError("broker gone"), True]),
    )
    write(tmp_path, TARGET, [on_target("t")])

    result = do_import(
        client, [entry("t"), entry("a"), "bad"], overwrite_existing=True
    )

    assert counts(result) == (1, 1, 0, 1)
    published = deps.mqtt_manager.publish_discovery.await_args_list
    assert [c.args[0].sensor_id for c in published] == ["t", "a"]


# --- Freshness history (#26) and anchored selectors (#27) ----------------------


HISTORY = {
    "last_success": "2026-01-01T00:00:00Z",
    "source_time": "2026-01-01T00:00:00Z",
    "source_text": "vor 4 Minuten",
    "confirmed_value": "57",
    "capture_status": "ok",
}
VEHICLE = {
    "track_freshness": True,
    "source_time_pattern": "vor .*",
    "source": {"anchored": {"anchor_text": "Laden", "before_text": "km"}},
}


def test_read_history_does_not_move_to_another_device(client, tmp_path):
    write(tmp_path, SOURCE, [entry("a", **VEHICLE, freshness=HISTORY)])

    exported = do_export(client)["sensors"]
    assert "freshness" not in exported[0]

    # Also when the import does carry it
    assert counts(do_import(client, [{**exported[0], "freshness": HISTORY}]))[0] == 1
    copy = saved(tmp_path)[0]
    assert copy["freshness"] is None
    assert copy["track_freshness"] is True
    assert copy["source_time_pattern"] == "vor .*"
    assert copy["source"]["anchored"]["anchor_text"] == "Laden"


def test_overwrite_keeps_the_read_history_of_the_target(client, tmp_path):
    write(tmp_path, TARGET, [on_target("t", "SOC", **VEHICLE, freshness=HISTORY)])

    do_import(client, [entry("a", "SOC", **VEHICLE)], overwrite_existing=True)
    kept = saved(tmp_path)[0]["freshness"]
    assert (kept["confirmed_value"], kept["source_text"]) == ("57", "vor 4 Minuten")

    # Another label no longer says when the value was measured
    other = {**VEHICLE, "source_time_pattern": "ago .*"}
    do_import(client, [entry("a", "SOC", **other)], overwrite_existing=True)
    kept = saved(tmp_path)[0]["freshness"]
    assert (kept["confirmed_value"], kept["source_text"]) == ("57", None)
