"""
Sensor Transfer - bulk export and import of a device's sensors.

Rules:
- An export leaves out the state read on the device (current value and so on)
  and names the entries that could not be loaded.
- Imported sensors belong to the target device. A sensor keeps its ID, so flows
  still find it after a restore, unless the ID is in use anywhere. Then it gets
  a new one, and links between imported sensors follow it.
- Every sensor is handled on its own: a bad one is reported, not fatal.
- If the device's sensor file cannot be read, nothing is exported or imported
  (EntryFileError).
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from pydantic import ValidationError

from core.sensors.freshness import carry_over_state
from core.sensors.sensor_models import SensorDefinition
from utils.entry_file_store import describe_validation_error

logger = logging.getLogger(__name__)

VALUE_FIELDS = ("current_value", "last_updated", "error_message")
# State read on the device; freshness is its read history (#26)
RUNTIME_FIELDS = (*VALUE_FIELDS, "freshness")

# Returns why a sensor is not acceptable, or None
SensorValidator = Callable[[SensorDefinition], Optional[str]]


@dataclass
class ImportResult:
    """What happened to each sensor of an import"""

    imported: int = 0
    updated: int = 0
    skipped: int = 0
    errors: List[Dict[str, str]] = field(default_factory=list)
    details: List[Dict[str, str]] = field(default_factory=list)
    saved: List[SensorDefinition] = field(default_factory=list)

    def add_error(self, label: str, error: str) -> None:
        self.errors.append({"sensor": label, "error": error})


def _label(raw: Any) -> str:
    """Something to recognise an unchecked sensor by"""
    if isinstance(raw, dict):
        return str(raw.get("friendly_name") or raw.get("sensor_id") or "unknown")
    return "unknown"


def _name_key(sensor: SensorDefinition) -> str:
    return sensor.friendly_name.lower().strip()


def export_device_sensors(sensor_manager, device_id: str) -> Dict[str, List[Dict]]:
    """
    Every sensor of a device, plus an error for each entry that is invalid.

    Raises:
        EntryFileError: If the device's sensor file cannot be read
    """
    sensors, invalid = sensor_manager.load_device_sensors(device_id)
    return {
        "sensors": [
            s.model_dump(mode="json", exclude=set(RUNTIME_FIELDS)) for s in sensors
        ],
        "errors": [{"sensor": _label(e.raw), "error": e.problem} for e in invalid],
    }


class SensorImporter:
    """Imports a list of unchecked sensors into one device"""

    def __init__(
        self,
        sensor_manager,
        device_id: str,
        stable_device_id: Optional[str],
        validate: SensorValidator,
        overwrite_existing: bool = False,
        skip_duplicates: bool = True,
    ):
        self.sensor_manager = sensor_manager
        self.device_id = device_id
        self.stable_device_id = stable_device_id
        self.validate = validate
        self.overwrite_existing = overwrite_existing
        self.skip_duplicates = skip_duplicates

    def run(self, raw_sensors: List[Any]) -> ImportResult:
        """
        Import the sensors.

        Raises:
            EntryFileError: If the device's sensor file cannot be read
        """
        existing, _ = self.sensor_manager.load_device_sensors(self.device_id)
        if not self.stable_device_id:
            known_ids = (s.stable_device_id for s in existing)
            self.stable_device_id = next(filter(None, known_ids), None)
        # Sensors that were there before and are not overwritten yet
        self._replaceable = list(existing)
        self._names = {_name_key(s) for s in existing}
        self._result = ImportResult()
        self._ids: Dict[str, str] = {}  # ID in the import: ID on this device

        for raw in raw_sensors:
            try:
                self._import_one(raw)
            except ValidationError as e:
                self._result.add_error(_label(raw), describe_validation_error(e))
            except Exception as e:
                self._result.add_error(_label(raw), str(e))
        self._update_links()
        return self._result

    def _update_links(self) -> None:
        """Links to an age label (#26) must point to the imported sensor."""
        for sensor in self._result.saved:
            link = sensor.source_time_sensor
            target = self._ids.get(link, link)
            if target == link:
                continue
            try:
                sensor.source_time_sensor = target
                self.sensor_manager.update_sensor(sensor)
            except Exception as e:
                self._result.add_error(sensor.friendly_name, str(e))

    def _import_one(self, raw: Any) -> None:
        sensor = self._parse(raw)
        old_id = sensor.sensor_id
        # Links in the import may mean a sensor that is already here and stays
        same_name = [s for s in self._replaceable if _name_key(s) == _name_key(sensor)]
        if old_id and len(same_name) == 1:
            self._ids[old_id] = same_name[0].sensor_id
        saved_before = len(self._result.saved)
        self._save(sensor)
        if old_id and len(self._result.saved) > saved_before:
            self._ids[old_id] = sensor.sensor_id

    def _save(self, sensor: SensorDefinition) -> None:
        if _name_key(sensor) not in self._names:
            self._create(sensor)
            return

        existing = self._find_replaceable(sensor) if self.overwrite_existing else None
        if existing:
            self._overwrite(existing, sensor)
        elif self.skip_duplicates:
            self._result.skipped += 1
            self._add_detail(sensor, "skipped (duplicate)")
        else:
            raise ValueError("Duplicate name exists")

    def _parse(self, raw: Any) -> SensorDefinition:
        """The sensor as part of the target device. Raises ValueError if bad."""
        if not isinstance(raw, dict):
            raise ValueError("expected an object with the sensor's settings")
        sensor = SensorDefinition.model_validate(
            {
                **{k: v for k, v in raw.items() if k not in RUNTIME_FIELDS},
                "device_id": self.device_id,
                "stable_device_id": self.stable_device_id,
            }
        )
        if not sensor.friendly_name.strip():
            raise ValueError("friendly_name cannot be empty")
        problem = self.validate(sensor)
        if problem:
            raise ValueError(problem)
        return sensor

    def _find_replaceable(self, sensor: SensorDefinition) -> Optional[SensorDefinition]:
        """The existing sensor of that name, by ID if several share the name"""
        same_name = [s for s in self._replaceable if _name_key(s) == _name_key(sensor)]
        same_id = [s for s in same_name if s.sensor_id == sensor.sensor_id]
        return next(iter(same_id or same_name), None)

    def _create(self, sensor: SensorDefinition) -> None:
        if sensor.sensor_id and self.sensor_manager.is_sensor_id_used(sensor.sensor_id):
            sensor.sensor_id = None  # create_sensor makes a new one
        self.sensor_manager.create_sensor(sensor)

        self._names.add(_name_key(sensor))
        self._result.imported += 1
        self._add_detail(sensor, "imported")
        self._result.saved.append(sensor)

    def _overwrite(self, existing: SensorDefinition, sensor: SensorDefinition) -> None:
        for name in ("sensor_id", "created_at", *VALUE_FIELDS):
            setattr(sensor, name, getattr(existing, name))
        carry_over_state(sensor, existing)
        self.sensor_manager.update_sensor(sensor)

        self._replaceable.remove(existing)
        self._result.updated += 1
        self._add_detail(sensor, "updated")
        self._result.saved.append(sensor)

    def _add_detail(self, sensor: SensorDefinition, action: str) -> None:
        self._result.details.append({"name": sensor.friendly_name, "action": action})


async def resolve_target_ids(
    adb_bridge, resolver, device_id: str
) -> tuple[str, Optional[str]]:
    """
    Connection ID and stable ID of the device an import goes to.

    The stable ID is None if it is not known and the device cannot be asked.
    """
    connection_id = resolver.resolve_to_connection_id(device_id)
    if connection_id:
        return connection_id, resolver.resolve_any_id(device_id)

    try:
        stable_id = await adb_bridge.get_device_serial(device_id)
    except Exception as e:
        logger.warning(f"[SensorTransfer] Could not get stable device ID: {e}")
        return device_id, None

    # An unreachable device gives its own ip:port back, with other separators
    if ":" in device_id and stable_id == _as_identifier(device_id):
        return device_id, None
    return device_id, stable_id


def _as_identifier(device_id: str) -> str:
    """device_id as ADBBridge.get_device_serial returns it when it has no serial"""
    return "".join(c if c.isascii() and c.isalnum() else "_" for c in device_id)


async def announce_sensors(mqtt_manager, sensors: List[SensorDefinition]) -> None:
    """Publish MQTT discovery, so Home Assistant shows imported sensors now"""
    if not mqtt_manager or not mqtt_manager.is_connected:
        return
    for sensor in sensors:
        try:
            await mqtt_manager.publish_discovery(sensor)
        except Exception as e:
            logger.error(
                f"[SensorTransfer] MQTT discovery failed for {sensor.sensor_id}: {e}"
            )
