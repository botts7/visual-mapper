"""A sensor file with a bad entry, or that cannot be parsed, must not be wiped.

SensorManager used to treat any load failure as "no sensors", so the next
create_sensor replaced the whole file with just the new sensor.
"""

import importlib
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
DEVICE = "PIXEL8ASERIAL"
FILE_NAME = f"sensors_{DEVICE}.json"


@pytest.fixture(scope="module")
def backend():
    with pytest.MonkeyPatch.context() as mp, patch.dict(sys.modules):
        mp.syspath_prepend(str(BACKEND))
        yield SimpleNamespace(
            manager=importlib.import_module("core.sensors.sensor_manager"),
            models=importlib.import_module("core.sensors.sensor_models"),
        )


@pytest.fixture
def manager(backend, tmp_path):
    resolver = SimpleNamespace(sanitize_for_filename=lambda i: i.replace(":", "_"))
    with patch.object(
        backend.manager, "get_device_identity_resolver", return_value=resolver
    ):
        yield backend.manager.SensorManager(data_dir=str(tmp_path))


def entry(sensor_id, **overrides):
    return {
        "sensor_id": sensor_id,
        "device_id": DEVICE,
        "stable_device_id": DEVICE,
        "friendly_name": f"Name {sensor_id}",
        "source": {"source_type": "element", "element_index": 1},
        "extraction_rule": {"method": "numeric"},
        **overrides,
    }


BAD = entry("bad", update_interval_seconds=1, not_an_option_yet={"keep": "me"})


def write(tmp_path, sensors, name=FILE_NAME, device_id=DEVICE):
    path = tmp_path / name
    path.write_text(
        json.dumps({"device_id": device_id, "sensors": sensors}), encoding="utf-8"
    )
    return path


def saved(path):
    return json.loads(path.read_text(encoding="utf-8"))["sensors"]


def saved_ids(path):
    return [s["sensor_id"] if isinstance(s, dict) else s for s in saved(path)]


def new_sensor(backend, sensor_id="new"):
    return backend.models.SensorDefinition(**entry(sensor_id))


def test_create_keeps_every_sensor_when_one_is_invalid(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a"), BAD, entry("c")])

    manager.create_sensor(new_sensor(backend))

    assert saved_ids(path) == ["a", "bad", "c", "new"]
    assert saved(path)[1] == BAD  # verbatim, unknown options included


def test_valid_sensors_stay_visible_next_to_an_invalid_one(manager, tmp_path):
    write(tmp_path, [entry("a"), BAD, "not a sensor", entry("c")])

    assert [s.sensor_id for s in manager.get_all_sensors(DEVICE)] == ["a", "c"]
    assert [s.sensor_id for s in manager.get_all_sensors()] == ["a", "c"]
    assert manager.get_sensor(DEVICE, "c").sensor_id == "c"
    assert manager.get_sensor(DEVICE, "bad") is None


def test_update_delete_and_import_keep_the_invalid_entry(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a"), BAD, "not a sensor", entry("c")])

    changed = manager.get_sensor(DEVICE, "a")
    changed.friendly_name = "Renamed"
    manager.update_sensor(changed)
    assert saved(path)[0]["friendly_name"] == "Renamed"
    assert saved(path)[1:3] == [BAD, "not a sensor"]

    assert manager.delete_sensor(DEVICE, "a") is True
    assert sorted(saved_ids(path)) == ["bad", "c", "not a sensor"]

    data = {"device_id": DEVICE, "sensors": [entry("bad"), entry("d")]}
    assert manager.import_sensors(data) == 1  # "bad" is already taken
    assert sorted(saved_ids(path)) == ["bad", "c", "d", "not a sensor"]

    manager.import_sensors(
        {"device_id": DEVICE, "sensors": [entry("e")]}, replace=True
    )
    assert sorted(saved_ids(path)) == ["bad", "e", "not a sensor"]
    assert BAD in saved(path)


def test_remap_keeps_the_invalid_entry(manager, tmp_path):
    old, new = "10.0.0.5:37001", "10.0.0.5:41234"
    path = write(tmp_path, [entry("a", device_id=old), BAD], device_id=old)

    assert [s.sensor_id for s in manager.remap_device_endpoint(DEVICE, new)] == ["a"]

    assert saved(path)[0]["device_id"] == new
    assert saved(path)[1] == BAD


def test_id_of_an_invalid_entry_cannot_be_reused(backend, manager, tmp_path):
    path = write(tmp_path, [BAD])
    before = path.read_bytes()

    with pytest.raises(ValueError, match="already exists"):
        manager.create_sensor(new_sensor(backend, "bad"))

    assert path.read_bytes() == before


def test_original_is_backed_up_once_per_set_of_invalid_entries(
    backend, manager, tmp_path
):
    path = write(tmp_path, [entry("a"), BAD])
    before = path.read_bytes()

    for sensor_id in ("n1", "n2", "n3"):
        manager.create_sensor(new_sensor(backend, sensor_id))

    backups = list(tmp_path.glob("*.bak"))
    assert [b.read_bytes() for b in backups] == [before]
    # Other code globs sensors_*.json, so a backup must not match it.
    assert list(tmp_path.glob("sensors_*.json")) == [path]


def test_no_backup_for_a_healthy_file(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a")])

    manager.create_sensor(new_sensor(backend))

    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "content",
    [
        b'{"device_id": "PIXEL8ASERIAL", "sensors": [{"sensor_id": "a"},]}',
        b"[]",
        b'{"device_id": "PIXEL8ASERIAL", "sensors": {"sensor_id": "a"}}',
        b'{"sensors": [{"sensor_id": "a"}]}',
        b'{"device_id": "\xff"}',
    ],
    ids=["trailing-comma", "not-an-object", "sensors-not-a-list", "no-device", "utf8"],
)
def test_unreadable_file_is_never_overwritten(backend, manager, tmp_path, content):
    path = tmp_path / FILE_NAME
    path.write_bytes(content)
    exported = {"device_id": DEVICE, "sensors": [entry("x")]}

    assert manager.get_all_sensors(DEVICE) == []
    for write_call in (
        lambda: manager.create_sensor(new_sensor(backend)),
        lambda: manager.update_sensor(new_sensor(backend)),
        lambda: manager.delete_all_sensors(DEVICE),
        lambda: manager.import_sensors(exported),
        lambda: manager.import_sensors(exported, replace=True),
    ):
        with pytest.raises(Exception, match=FILE_NAME):
            write_call()
    assert manager.delete_sensor(DEVICE, "a") is False

    assert path.read_bytes() == content
    assert list(tmp_path.iterdir()) == [path]


def test_empty_file_holds_nothing_so_it_can_be_replaced(backend, manager, tmp_path):
    path = tmp_path / FILE_NAME
    path.write_bytes(b"")

    manager.create_sensor(new_sensor(backend))

    assert saved_ids(path) == ["new"]


def test_log_names_sensor_and_field_once(manager, tmp_path, caplog):
    write(tmp_path, [entry("a"), BAD])

    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            manager.get_all_sensors(DEVICE)

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    for part in ("'bad'", "Name bad", FILE_NAME, "update_interval_seconds"):
        assert part in errors[0]


@pytest.mark.parametrize("broken_call", ["fsync", "replace"])
def test_failed_write_leaves_the_old_file(backend, manager, tmp_path, broken_call):
    path = write(tmp_path, [entry("a")])
    before = path.read_bytes()

    with patch(f"os.{broken_call}", side_effect=OSError("disk full")):
        with pytest.raises(RuntimeError):
            manager.create_sensor(new_sensor(backend))

    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_delete_found_by_search_saves_to_the_file_it_came_from(manager, tmp_path):
    """The list-level device_id can name another file, which must stay intact."""
    other = write(tmp_path, [entry("keep", device_id="OTHER")], "sensors_OTHER.json", "OTHER")
    path = write(tmp_path, [entry("a"), entry("b")], "sensors_old.json", "OTHER")
    before = other.read_bytes()

    assert manager.delete_sensor(DEVICE, "a") is True

    assert other.read_bytes() == before
    assert saved_ids(path) == ["b"]
