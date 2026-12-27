"""An action file with a bad entry, or that cannot be parsed, must not be wiped.

ActionManager used to treat any load failure as "no actions", so the next save
replaced the whole file.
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
FILE_NAME = f"actions_{DEVICE}.json"


@pytest.fixture(scope="module")
def backend():
    with pytest.MonkeyPatch.context() as mp, patch.dict(sys.modules):
        mp.syspath_prepend(str(BACKEND))
        yield SimpleNamespace(
            manager=importlib.import_module("utils.action_manager"),
            models=importlib.import_module("utils.action_models"),
        )


@pytest.fixture
def manager(backend, tmp_path):
    return backend.manager.ActionManager(data_dir=str(tmp_path))


def entry(action_id, **overrides):
    action = {
        "action_type": "tap",
        "name": f"Name {action_id}",
        "device_id": DEVICE,
        "x": 1,
        "y": 2,
        **overrides,
    }
    return {"id": action_id, "action": action, "stable_device_id": "STABLE"}


BAD = {**entry("bad", x=-5), "not_an_option_yet": {"keep": "me"}}


def write(tmp_path, actions, name=FILE_NAME):
    path = tmp_path / name
    path.write_text(json.dumps(actions), encoding="utf-8")
    return path


def saved(path):
    return json.loads(path.read_text(encoding="utf-8"))


def saved_ids(path):
    return [a["id"] if isinstance(a, dict) else a for a in saved(path)]


def new_action(backend):
    return backend.models.TapAction(name="New", device_id=DEVICE, x=3, y=4)


def test_create_keeps_every_action_when_one_is_invalid(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a"), BAD, entry("c")])

    created = manager.create_action(DEVICE, new_action(backend))

    assert saved_ids(path) == ["a", "bad", "c", created.id]
    assert saved(path)[1] == BAD  # verbatim, unknown options included


def test_valid_actions_stay_visible_next_to_an_invalid_one(manager, tmp_path):
    write(tmp_path, [entry("a"), BAD, "not an action", entry("c")])

    for listed in (
        manager.list_actions(DEVICE),
        manager.list_actions("STABLE"),
        manager.list_actions(),
        manager.get_enabled_actions(DEVICE),
    ):
        assert [a.id for a in listed] == ["a", "c"]
    assert manager.get_action(DEVICE, "c").id == "c"


def test_every_other_change_keeps_the_invalid_entry(manager, tmp_path):
    path = write(tmp_path, [entry("a"), BAD, "not an action", entry("c")])

    manager.update_action(DEVICE, "a", tags=["t"])
    manager.record_execution(DEVICE, "a", True, "ok")
    assert (saved(path)[0]["tags"], saved(path)[0]["execution_count"]) == (["t"], 1)
    assert saved(path)[1:3] == [BAD, "not an action"]

    manager.delete_action(DEVICE, "a")
    assert manager.import_actions(DEVICE, json.dumps([entry("d")])) == 1
    assert BAD in saved(path)
    assert "not an action" in saved(path)
    assert len(saved(path)) == 4


def test_update_that_would_make_the_action_invalid_fails(manager, tmp_path):
    path = write(tmp_path, [entry("a")])
    before = path.read_bytes()

    with pytest.raises(Exception, match="max_navigation_attempts"):
        manager.update_action(DEVICE, "a", max_navigation_attempts=99)

    assert path.read_bytes() == before


def test_original_is_backed_up_once_per_set_of_invalid_entries(
    backend, manager, tmp_path
):
    path = write(tmp_path, [entry("a"), BAD])
    before = path.read_bytes()

    for _ in range(3):
        manager.create_action(DEVICE, new_action(backend))

    assert [b.read_bytes() for b in tmp_path.glob("*.bak")] == [before]
    assert list(tmp_path.glob("actions_*.json")) == [path]


def test_no_backup_for_a_healthy_file(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a")])

    manager.create_action(DEVICE, new_action(backend))

    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "content",
    [b'[{"id": "a"},]', b'{"actions": []}', b"\xff"],
    ids=["trailing-comma", "not-a-list", "utf8"],
)
def test_unreadable_file_is_never_overwritten(backend, manager, tmp_path, content):
    path = tmp_path / FILE_NAME
    path.write_bytes(content)

    assert manager.list_actions(DEVICE) == []
    for write_call in (
        lambda: manager.create_action(DEVICE, new_action(backend)),
        lambda: manager.update_action(DEVICE, "a", tags=["t"]),
        lambda: manager.delete_action(DEVICE, "a"),
        lambda: manager.import_actions(DEVICE, json.dumps([entry("x")])),
    ):
        with pytest.raises(Exception, match=FILE_NAME):
            write_call()
    manager.record_execution(DEVICE, "a", True, "ok")

    assert path.read_bytes() == content
    assert list(tmp_path.iterdir()) == [path]


def test_log_names_action_and_field_once(manager, tmp_path, caplog):
    write(tmp_path, [entry("a"), BAD])

    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            manager.list_actions(DEVICE)

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    for part in ("'bad'", "Name bad", FILE_NAME, "action.tap.x"):
        assert part in errors[0]


def test_failed_write_leaves_the_old_file(backend, manager, tmp_path):
    path = write(tmp_path, [entry("a")])
    before = path.read_bytes()

    with patch("os.replace", side_effect=OSError("disk full")):
        with pytest.raises(Exception, match="disk full"):
            manager.create_action(DEVICE, new_action(backend))

    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_action_file_named_after_an_ip_address_can_be_saved(backend, manager):
    """The name has a colon, which on Windows rules out a temp file and move"""
    address = "10.0.0.5:5555"

    manager.create_action(address, new_action(backend))
    manager.create_action(address, new_action(backend))

    assert len(manager.list_actions(address)) == 2
