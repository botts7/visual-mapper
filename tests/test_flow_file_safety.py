"""A flow file with a bad entry, or that cannot be parsed, must not be wiped.

FlowManager used to treat any load failure as "no flows", cache that, and
replace the whole file on the next save. The duplicate file cleanup deleted
files it had failed to read.
"""

import asyncio
import importlib
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
DEVICE = "PIXEL8ASERIAL"
FILE_NAME = f"flows_{DEVICE}.json"
UNREADABLE = b'{"device_id": "PIXEL8ASERIAL", "flows": [{"flow_id": "a"},]}'


@pytest.fixture(scope="module")
def backend():
    with pytest.MonkeyPatch.context() as mp, patch.dict(sys.modules):
        mp.syspath_prepend(str(BACKEND))
        yield SimpleNamespace(
            manager=importlib.import_module("core.flows.flow_manager"),
            models=importlib.import_module("core.flows.flow_models"),
            migration=importlib.import_module("routes.migration"),
            routes=importlib.import_module("routes.flows"),
            service=importlib.import_module("services.flow_service"),
        )


@pytest.fixture
def aliases():
    """Device ID -> stable ID, as the identity resolver would map them"""
    return {}


@pytest.fixture
def manager(backend, tmp_path, aliases):
    resolver = SimpleNamespace(
        sanitize_for_filename=lambda i: aliases.get(i, i)
        .replace(":", "_")
        .replace(".", "_")
    )
    with patch.object(
        backend.manager, "get_device_identity_resolver", return_value=resolver
    ):
        yield backend.manager.FlowManager(
            storage_dir=str(tmp_path / "flows"),
            template_dir=str(tmp_path / "templates"),
            data_dir=str(tmp_path / "data"),
        )


@pytest.fixture
def flows_dir(manager):
    return manager.storage_dir


def entry(flow_id, **overrides):
    return {
        "flow_id": flow_id,
        "device_id": DEVICE,
        "stable_device_id": DEVICE,
        "name": f"Name {flow_id}",
        "steps": [{"step_type": "go_home"}],
        **overrides,
    }


BAD = entry("bad", update_interval_seconds=1, not_an_option_yet={"keep": "me"})


def write(flows_dir, flows, name=FILE_NAME, device_id=DEVICE):
    path = flows_dir / name
    path.write_text(
        json.dumps({"device_id": device_id, "flows": flows}), encoding="utf-8"
    )
    return path


def saved(path):
    return json.loads(path.read_text(encoding="utf-8"))["flows"]


def saved_ids(path):
    return [f["flow_id"] if isinstance(f, dict) else f for f in saved(path)]


def new_flow(backend, flow_id="new", **overrides):
    return backend.models.SensorCollectionFlow(**entry(flow_id, **overrides))


def ids(flows):
    return sorted(f.flow_id for f in flows)


def test_create_keeps_every_flow_when_one_is_invalid(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a"), BAD, entry("c")])

    assert manager.create_flow(new_flow(backend)) is True

    assert saved_ids(path) == ["a", "bad", "c", "new"]
    assert saved(path)[1] == BAD  # verbatim, unknown options included


def test_valid_flows_stay_visible_next_to_an_invalid_one(manager, flows_dir):
    write(flows_dir, [entry("a"), BAD, "not a flow", entry("c")], "flows_x.json")
    write(flows_dir, [entry("d", device_id="D"), BAD], "flows_D.json", "D")

    assert ids(manager.get_all_flows()) == ["a", "c", "d"]
    assert ids(manager.get_device_flows(DEVICE)) == ["a", "c", "d"]  # by stable ID
    assert ids(manager.get_device_flows("D")) == ["d"]
    assert manager.get_flow("D", "d").flow_id == "d"
    assert manager.get_flow("D", "bad") is None


def test_update_delete_and_import_keep_the_invalid_entry(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a"), BAD, "not a flow", entry("c")])

    assert manager.update_flow(new_flow(backend, "a", name="Renamed")) is True
    assert saved(path)[0]["name"] == "Renamed"
    assert saved(path)[1:3] == [BAD, "not a flow"]

    assert manager.delete_flow(DEVICE, "a") is True
    assert sorted(saved_ids(path)) == ["bad", "c", "not a flow"]

    data = {"device_id": DEVICE, "flows": [entry("e")]}
    assert manager.import_flows(DEVICE, data) is True
    assert sorted(saved_ids(path)) == ["bad", "e", "not a flow"]
    assert BAD in saved(path)


def test_importing_a_corrected_flow_replaces_the_invalid_one(manager, flows_dir):
    path = write(flows_dir, [entry("a"), BAD, {**BAD, "flow_id": ["odd"]}])

    data = {"device_id": DEVICE, "flows": [entry("a"), entry("bad")]}
    assert manager.import_flows(DEVICE, data) is True

    assert saved_ids(path) == ["a", "bad", ["odd"]]
    assert "bad" in ids(manager.get_all_flows())
    assert len(list(flows_dir.glob("*.bak"))) == 1  # Still has the old one


def export_one(backend, manager, flow_id):
    """What the export button downloads, after a trip through a file"""
    service = backend.service.FlowService.__new__(backend.service.FlowService)
    service.flow_manager = manager
    exported = asyncio.run(backend.routes.export_flow(DEVICE, flow_id, service))
    return json.loads(json.dumps(exported, default=str))


def test_importing_a_single_flow_keeps_the_others(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a"), BAD, entry("c")])
    exported = export_one(backend, manager, "a")
    assert exported["export_type"] == "single_flow"  # Shown in the preview

    manager.update_flow(new_flow(backend, "a", name="Changed"))
    assert manager.import_flows(DEVICE, exported) is True
    assert saved_ids(path) == ["a", "bad", "c"]
    assert saved(path)[0]["name"] == "Name a"

    assert manager.delete_flow(DEVICE, "a") is True
    del exported["export_type"]  # Exports from older versions
    assert manager.import_flows(DEVICE, exported) is True
    assert sorted(saved_ids(path)) == ["a", "bad", "c"]


@pytest.mark.parametrize("single", [True, False])
def test_flows_imported_to_another_device_belong_to_it(
    backend, manager, flows_dir, single
):
    source = write(flows_dir, [entry("a")])
    before = source.read_bytes()
    data = json.loads(before)
    if single:
        data = export_one(backend, manager, "a")

    assert manager.import_flows("OTHER", data) is True

    (flow,) = saved(flows_dir / "flows_OTHER.json")
    assert (flow["device_id"], flow["stable_device_id"]) == ("OTHER", None)
    # Lists and the scheduler go by flow ID, so the copy needs its own
    assert ids(manager.get_all_flows()) == ["a", "a_OTHER"]
    assert source.read_bytes() == before

    assert manager.import_flows("OTHER", data) is True  # Replaces the copy
    assert ids(manager.get_all_flows()) == ["a", "a_OTHER"]


def test_imported_flows_are_scheduled_right_away(backend, manager, flows_dir):
    write(flows_dir, [entry("a")])
    scheduler_module = importlib.import_module("core.flows.flow_scheduler")

    async def run():
        scheduler = scheduler_module.FlowScheduler(MagicMock(), manager)
        deps = SimpleNamespace(flow_manager=manager, flow_scheduler=scheduler)
        with (
            patch.object(backend.routes, "get_deps", return_value=deps),
            patch.object(scheduler, "_run_periodic_flow", lambda _: asyncio.sleep(60)),
        ):
            await scheduler.reload_flows(DEVICE)
            running = scheduler._periodic_tasks["a"]
            exported = {"flow": entry("a")}
            await backend.routes.import_flows("OTHER", exported)
            tasks = dict(scheduler._periodic_tasks)
        for task in tasks.values():
            task.cancel()
        return running, tasks

    running, tasks = asyncio.run(run())

    assert sorted(tasks) == ["a", "a_OTHER"]
    assert tasks["a"] is running  # The other device's flow is not disturbed


def test_import_to_a_new_address_keeps_the_stable_id(manager, flows_dir, aliases):
    aliases["10.0.0.5:5555"] = DEVICE
    data = {"device_id": DEVICE, "flows": [entry("a")]}

    assert manager.import_flows("10.0.0.5:5555", data) is True

    (flow,) = saved(flows_dir / FILE_NAME)
    assert flow["device_id"] == "10.0.0.5:5555"
    assert flow["stable_device_id"] == DEVICE


@pytest.mark.parametrize(
    "data",
    [
        {"device_id": DEVICE},
        {"device_id": DEVICE, "sensors": []},
        {"device_id": DEVICE, "flow": None},
        {"device_id": DEVICE, "flow": {"flow_id": "x"}},
    ],
    ids=["nothing", "sensor-export", "empty-flow", "invalid-flow"],
)
def test_import_without_usable_flows_changes_nothing(manager, flows_dir, data):
    path = write(flows_dir, [entry("a")])
    before = path.read_bytes()

    assert manager.import_flows(DEVICE, data) is False

    assert path.read_bytes() == before


def test_flow_changed_to_an_invalid_value_is_not_saved(manager, flows_dir):
    path = write(flows_dir, [entry("a")])
    before = path.read_bytes()
    flow = manager.get_flow(DEVICE, "a")
    flow.flow_timeout = 330  # Over the limit; assignments are not validated

    assert manager.update_flow(flow) is False

    assert path.read_bytes() == before


def test_long_flow_is_saved_with_its_own_timeout(backend, manager, flows_dir):
    """The executor extends the timeout, which used to end up in the file"""
    path = write(
        flows_dir,
        [entry("a", steps=[], auto_wake_before=False, auto_sleep_after=False)],
    )
    executor_module = importlib.import_module("core.flows.flow_executor")
    executor = executor_module.FlowExecutor(
        adb_bridge=AsyncMock(),
        sensor_manager=MagicMock(),
        text_extractor=MagicMock(),
        mqtt_manager=MagicMock(),
        flow_manager=manager,
        screenshot_stitcher=MagicMock(),
    )

    with patch.object(executor, "_calculate_dynamic_timeout", return_value=330):
        asyncio.run(executor.execute_flow(manager.get_flow(DEVICE, "a")))

    assert saved(path)[0]["execution_count"] == 1
    assert saved(path)[0]["flow_timeout"] == 60


def test_id_of_an_invalid_entry_cannot_be_reused(backend, manager, flows_dir):
    path = write(flows_dir, [BAD])
    before = path.read_bytes()

    assert manager.create_flow(new_flow(backend, "bad")) is False

    assert path.read_bytes() == before


def test_original_is_backed_up_once_per_set_of_invalid_entries(
    backend, manager, flows_dir
):
    path = write(flows_dir, [entry("a"), BAD])
    before = path.read_bytes()

    for flow_id in ("n1", "n2", "n3"):
        assert manager.create_flow(new_flow(backend, flow_id)) is True

    assert [b.read_bytes() for b in flows_dir.glob("*.bak")] == [before]
    # Other code globs flows_*.json, so a backup must not match it.
    assert list(flows_dir.glob("flows_*.json")) == [path]


def test_no_backup_for_a_healthy_file(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a")])

    assert manager.create_flow(new_flow(backend)) is True

    assert list(flows_dir.iterdir()) == [path]


@pytest.mark.parametrize(
    "content",
    [UNREADABLE, b"[]", b'{"device_id": "PIXEL8ASERIAL", "flows": {}}', b"\xff"],
    ids=["trailing-comma", "not-an-object", "flows-not-a-list", "utf8"],
)
def test_unreadable_file_is_never_overwritten(backend, manager, flows_dir, content):
    path = flows_dir / FILE_NAME
    path.write_bytes(content)
    exported = {"device_id": DEVICE, "flows": [entry("x")]}

    assert manager.get_device_flows(DEVICE) == []
    assert manager.create_flow(new_flow(backend)) is False
    assert manager.update_flow(new_flow(backend)) is False
    assert manager.delete_flow(DEVICE, "a") is False
    assert manager.import_flows(DEVICE, exported) is False

    assert path.read_bytes() == content
    assert list(flows_dir.iterdir()) == [path]


def test_file_broken_while_running(backend, manager, flows_dir):
    """Known flows keep running, nothing is saved until the file is fixed"""
    path = write(flows_dir, [entry("a")])
    assert ids(manager.get_device_flows(DEVICE)) == ["a"]

    path.write_bytes(UNREADABLE)
    assert manager.get_flow(DEVICE, "a").flow_id == "a"
    assert manager.create_flow(new_flow(backend)) is False
    assert path.read_bytes() == UNREADABLE

    write(flows_dir, [entry("a"), entry("fixed")])
    assert manager.create_flow(new_flow(backend)) is True
    assert saved_ids(path) == ["a", "fixed", "new"]


def test_entry_fixed_on_disk_is_not_lost_to_the_cache(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a"), BAD])
    assert ids(manager.get_device_flows(DEVICE)) == ["a"]

    write(flows_dir, [entry("a"), entry("bad")])
    assert manager.create_flow(new_flow(backend)) is True

    assert saved_ids(path) == ["a", "bad", "new"]


def test_two_ids_of_one_device_do_not_overwrite_each_other(
    backend, manager, flows_dir, aliases
):
    address = "10.0.0.5:5555"
    aliases[address] = DEVICE
    path = write(flows_dir, [entry("a")])
    manager.get_device_flows(address)
    manager.get_device_flows(DEVICE)

    assert manager.create_flow(new_flow(backend, "n1", device_id=address)) is True
    assert manager.create_flow(new_flow(backend, "n2")) is True

    assert saved_ids(path) == ["a", "n1", "n2"]


def test_known_flows_survive_a_device_getting_its_stable_id(
    backend, manager, flows_dir, aliases
):
    address = "10.0.0.5:5555"
    write(flows_dir, [entry("a", device_id=address)], "flows_10_0_0_5_5555.json", address)
    assert ids(manager.get_device_flows(address)) == ["a"]

    aliases[address] = DEVICE  # From now on another, missing file is used

    assert manager.update_flow(new_flow(backend, "a", device_id=address)) is True
    assert saved_ids(flows_dir / FILE_NAME) == ["a"]


def test_log_names_flow_and_field_once(manager, flows_dir, caplog):
    write(flows_dir, [entry("a"), BAD])

    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            manager.get_all_flows()

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    for part in ("'bad'", "Name bad", FILE_NAME, "update_interval_seconds"):
        assert part in errors[0]


def test_failed_write_is_reported_and_leaves_the_old_file(backend, manager, flows_dir):
    path = write(flows_dir, [entry("a")])
    before = path.read_bytes()
    exported = {"device_id": DEVICE, "flows": [entry("x")]}

    with patch("os.replace", side_effect=OSError("disk full")):
        assert manager.create_flow(new_flow(backend)) is False
        assert manager.update_flow(new_flow(backend, "a", name="Renamed")) is False
        assert manager.delete_flow(DEVICE, "a") is False
        assert manager.import_flows(DEVICE, exported) is False

    assert path.read_bytes() == before
    assert list(flows_dir.iterdir()) == [path]
    # The unsaved changes must not live on in memory either
    assert [f.name for f in manager.get_device_flows(DEVICE)] == ["Name a"]


def test_api_does_not_call_a_flow_missing_when_the_save_failed(
    backend, manager, flows_dir
):
    write(flows_dir, [entry("a")])
    service = backend.service.FlowService.__new__(backend.service.FlowService)
    service.flow_manager = manager

    with patch("os.replace", side_effect=OSError("disk full")):
        with pytest.raises(backend.service.HTTPException) as failed:
            service.delete_flow(DEVICE, "a")
    with pytest.raises(backend.service.HTTPException) as missing:
        service.delete_flow(DEVICE, "nope")

    assert (failed.value.status_code, missing.value.status_code) == (500, 404)


def test_same_flow_in_two_files_keeps_the_latest_run(manager, flows_dir):
    old, new = "2026-12-01 10:00:00", "2026-12-02T10:00:00Z"
    write(flows_dir, [entry("never"), entry("a", name="Old", last_executed=old)], "flows_1.json")
    write(flows_dir, [entry("a", name="New", last_executed=new), entry("b")], "flows_2.json")
    write(flows_dir, [entry("a", name="Never"), entry("c")], "flows_3.json")

    flows = {f.flow_id: f for f in manager.get_all_flows()}

    assert sorted(flows) == ["a", "b", "c", "never"]
    assert flows["a"].name == "New"


# --- Duplicate file cleanup -------------------------------------------------


def ip_file(flows_dir, port, flows):
    device_id = f"10.0.0.5:{port}"
    flows = [{**f, "device_id": device_id} if isinstance(f, dict) else f for f in flows]
    return write(flows_dir, flows, f"flows_10_0_0_5_{port}.json", device_id)


def cleanup(backend, manager):
    deps = SimpleNamespace(flow_manager=manager)
    with patch.object(backend.migration, "get_deps", return_value=deps):
        return asyncio.run(backend.migration.cleanup_duplicate_flow_files())


OLD_RUN = {"last_executed": "2026-12-01T10:00:00Z"}
NEW_RUN = {"last_executed": "2026-12-02T10:00:00Z"}


def test_cleanup_merges_readable_files(backend, manager, flows_dir):
    old = ip_file(flows_dir, 1111, [entry("a", name="Old", **OLD_RUN), entry("b")])
    new = ip_file(flows_dir, 2222, [entry("a", name="New", **NEW_RUN)])
    manager.get_device_flows("10.0.0.5:2222")  # Cached before the cleanup

    result = cleanup(backend, manager)

    assert (result["files_consolidated"], result["files_removed"]) == (1, 1)
    assert not old.exists()
    flows = {f["flow_id"]: f for f in saved(new)}
    assert sorted(flows) == ["a", "b"]
    assert flows["a"]["name"] == "New"
    assert {f["device_id"] for f in flows.values()} == {"10.0.0.5:2222"}
    assert ids(manager.get_device_flows("10.0.0.5:2222")) == ["a", "b"]


@pytest.mark.parametrize(
    "bad", [BAD, "not a flow", {"name": "no id"}], ids=["field", "text", "no-id"]
)
def test_cleanup_leaves_files_with_invalid_entries_alone(
    backend, manager, flows_dir, bad
):
    ip_file(flows_dir, 1111, [entry("a", **OLD_RUN)])
    ip_file(flows_dir, 2222, [entry("b", **NEW_RUN)])
    partly_bad = ip_file(flows_dir, 3333, [entry("c"), bad])
    before = partly_bad.read_bytes()

    result = cleanup(backend, manager)

    assert result["files_removed"] == 1
    assert result["files_skipped"] == [partly_bad.name]
    assert partly_bad.read_bytes() == before


def test_cleanup_never_deletes_a_file_it_could_not_read(backend, manager, flows_dir):
    ip_file(flows_dir, 1111, [entry("a", **NEW_RUN)])
    unreadable = flows_dir / "flows_10_0_0_5_2222.json"
    unreadable.write_bytes(UNREADABLE)

    result = cleanup(backend, manager)

    assert unreadable.read_bytes() == UNREADABLE
    assert result["files_removed"] == 0
    assert result["files_skipped"] == [unreadable.name]


def test_cleanup_deletes_nothing_when_the_merged_file_cannot_be_saved(
    backend, manager, flows_dir
):
    paths = [
        ip_file(flows_dir, 1111, [entry("a", **OLD_RUN)]),
        ip_file(flows_dir, 2222, [entry("b", **NEW_RUN)]),
    ]
    before = [p.read_bytes() for p in paths]

    with patch("os.replace", side_effect=OSError("disk full")):
        with pytest.raises(backend.migration.HTTPException) as error:
            cleanup(backend, manager)
    # Not str(error): older Starlette leaves it empty
    assert "disk full" in error.value.detail

    assert [p.read_bytes() for p in paths] == before


def test_stable_id_migration_does_not_count_failed_saves(backend, manager, flows_dir):
    ip_file(flows_dir, 1111, [entry("a", stable_device_id=None)])

    async def devices():
        return [{"id": "10.0.0.5:1111"}]

    async def serial(_):
        return DEVICE

    deps = SimpleNamespace(
        flow_manager=manager,
        adb_bridge=SimpleNamespace(get_devices=devices, get_device_serial=serial),
        sensor_manager=SimpleNamespace(get_device_list=list),
    )
    with patch.object(backend.migration, "get_deps", return_value=deps):
        with patch("os.replace", side_effect=OSError("disk full")):
            failed = asyncio.run(backend.migration.migrate_all_stable_ids())
        worked = asyncio.run(backend.migration.migrate_all_stable_ids())

    assert (failed["flows_migrated"], failed["flows_failed"]) == (0, 1)
    assert (worked["flows_migrated"], worked["flows_failed"]) == (1, 0)
