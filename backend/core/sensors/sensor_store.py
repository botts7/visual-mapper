"""
Visual Mapper - Sensor Store

Reads and writes sensors_*.json files without losing data that cannot be read.

- An entry that fails validation is skipped, logged with its sensor and field,
  and written back unchanged on every save.
- A file that cannot be parsed at all is never overwritten. Loading it for a
  change raises SensorFileError until someone fixes the file.
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Set

from pydantic import ValidationError

from utils.atomic_file import write_bytes_atomic

from .sensor_models import SensorDefinition, SensorList

logger = logging.getLogger(__name__)

MAX_LOGGED_VALUE = 80


class SensorFileError(RuntimeError):
    """A sensor file exists but its content cannot be read"""


@dataclass
class InvalidEntry:
    """An entry of the sensors list that is not a valid SensorDefinition"""

    index: int
    raw: Any
    problem: str

    @property
    def sensor_id(self) -> Any:
        return self.raw.get("sensor_id") if isinstance(self.raw, dict) else None

    def describe(self) -> str:
        name = self.raw.get("friendly_name") if isinstance(self.raw, dict) else None
        label = f"Sensor {self.sensor_id!r}"
        if name:
            label += f" ({name})"
        return f"{label}, entry {self.index + 1}: {self.problem}"


@dataclass
class SensorFileContent:
    """The usable sensors of a file, plus the entries that must be preserved"""

    sensor_list: SensorList
    invalid: List[InvalidEntry] = field(default_factory=list)
    original: bytes = b""

    @property
    def sensor_ids(self) -> Set[str]:
        """Every ID in use, including those of invalid entries"""
        ids = [s.sensor_id for s in self.sensor_list.sensors]
        ids += [e.sensor_id for e in self.invalid]
        return {i for i in ids if isinstance(i, str)}


def _describe_validation_error(error: ValidationError) -> str:
    """One line naming each bad field, the reason and the value found"""
    problems = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        problem = f"{location}: {item['msg']}" if location else item["msg"]
        if item["type"] != "missing":
            value = repr(item["input"])
            if len(value) > MAX_LOGGED_VALUE:
                value = value[:MAX_LOGGED_VALUE] + "..."
            problem += f" (got {value})"
        problems.append(problem)
    return "; ".join(problems)


def _parse(content: bytes) -> SensorFileContent:
    """Parse file content. Raises ValueError if it is not a sensor list."""
    data = json.loads(content.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object with device_id and sensors")
    entries = data.get("sensors", [])
    if not isinstance(entries, list):
        raise ValueError("sensors must be a list")
    try:
        sensor_list = SensorList(**{**data, "sensors": []})
    except ValidationError as e:
        raise ValueError(_describe_validation_error(e)) from e

    invalid = []
    for index, raw in enumerate(entries):
        try:
            sensor_list.sensors.append(SensorDefinition.model_validate(raw))
        except ValidationError as e:
            invalid.append(InvalidEntry(index, raw, _describe_validation_error(e)))
    return SensorFileContent(sensor_list, invalid, content)


class SensorStore:
    """Loads and saves sensor files"""

    def __init__(self):
        # Files are re-read on every sensor update, so remember what was
        # already reported and only log a problem again when it changes.
        self._reported: Dict[Path, str] = {}

    def load(self, path: Path, device_id: str) -> SensorFileContent:
        """
        Read a sensor file, skipping invalid entries.

        A missing or empty file gives an empty list for device_id.

        Raises:
            SensorFileError: If the file has content that cannot be read
        """
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            content = b""
        except OSError as e:
            raise self._unreadable(path, e) from e

        if not content.strip():
            return SensorFileContent(SensorList(device_id=device_id, sensors=[]))

        try:
            loaded = _parse(content)
        except (ValueError, RecursionError) as e:
            raise self._unreadable(path, e) from e

        if loaded.invalid:
            details = " | ".join(e.describe() for e in loaded.invalid)
            self._report(
                path,
                f"[SensorStore] Skipped {len(loaded.invalid)} invalid sensor(s) in "
                f"{path.name} (kept in the file, fix and save it to use them): "
                f"{details}",
            )
        else:
            self._reported.pop(path, None)
        return loaded

    def save(self, path: Path, sensor_list: SensorList) -> None:
        """
        Write a sensor list, carrying over the file's invalid entries.

        The file is read again first, so entries the caller never saw survive.
        If it has invalid entries it is also copied to a .bak file, once per
        distinct set of invalid entries.

        Raises:
            SensorFileError: If the current file cannot be read
            OSError: If writing fails (the current file is left as it was)
        """
        current = self.load(path, sensor_list.device_id)

        data = sensor_list.model_dump(mode="json")
        for entry in current.invalid:  # Ascending, so original positions hold
            data["sensors"].insert(entry.index, entry.raw)
        content = json.dumps(data, indent=2).encode("utf-8")

        if current.invalid:
            self._backup(path, current)
        write_bytes_atomic(path, content)

    def _backup(self, path: Path, current: SensorFileContent) -> None:
        raw_entries = json.dumps([e.raw for e in current.invalid]).encode("utf-8")
        digest = hashlib.sha256(raw_entries).hexdigest()[:8]
        backup_path = path.with_name(f"{path.name}.{digest}.bak")
        if not backup_path.exists():
            write_bytes_atomic(backup_path, current.original)
            logger.warning(
                f"[SensorStore] Copied {path.name} to {backup_path.name} before "
                f"saving, because it has invalid sensors"
            )

    def _unreadable(self, path: Path, error: Exception) -> SensorFileError:
        message = (
            f"Cannot read sensor file {path.name}, so it will not be changed. "
            f"Fix or remove the file. Reason: {error}"
        )
        self._report(path, f"[SensorStore] {message}")
        return SensorFileError(message)

    def _report(self, path: Path, message: str) -> None:
        if self._reported.get(path) != message:
            self._reported[path] = message
            logger.error(message)
