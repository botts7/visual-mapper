"""
Visual Mapper - Sensor Manager
Version: 0.0.5 (Stable Device ID Support)

Manages sensor storage, CRUD operations, and persistence.

Uses stable_device_id (hardware serial) for file naming and sensor IDs
to ensure sensors persist across wireless debugging port changes.
"""

import json
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from datetime import datetime, timezone
import logging

from .sensor_models import SensorDefinition, SensorList
from services.device_identity import get_device_identity_resolver
from utils.entry_file_store import EntryFileError, EntryFileStore, InvalidEntry

logger = logging.getLogger(__name__)


class SensorManager:
    """Manages sensor definitions for devices"""

    def __init__(self, data_dir: str = "data"):
        """
        Initialize sensor manager

        Args:
            data_dir: Directory to store sensor definition files
        """
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._store = EntryFileStore(
            kind="sensor",
            entry_model=SensorDefinition,
            id_key="sensor_id",
            name_path=("friendly_name",),
            list_model=SensorList,
            entries_key="sensors",
        )
        logger.info(f"[SensorManager] Initialized with data_dir={self.data_dir}")

    def _load_all_sensors(self):
        """
        Reload sensors from disk.

        SensorManager doesn't cache, so this is a no-op.
        Called after device migration for consistency with FlowManager.
        """
        logger.info("[SensorManager] Reload requested (no-op, sensors load fresh each time)")

    def _get_sensor_file(self, device_id: str) -> Path:
        """
        Get sensor file path for device.

        Uses stable_device_id (hardware serial) for filename to ensure
        sensors persist across wireless debugging port changes.
        """
        resolver = get_device_identity_resolver(str(self.data_dir))
        safe_device_id = resolver.sanitize_for_filename(device_id)
        return self.data_dir / f"sensors_{safe_device_id}.json"

    def _read_sensors(self, sensor_file: Path) -> List[SensorDefinition]:
        """Sensors of a file for read-only use; none if it cannot be read"""
        try:
            return self._store.load(sensor_file, "").document.sensors
        except EntryFileError:
            return []  # Already logged by the store

    def _save_sensor_list(self, sensor_file: Path, sensor_list: SensorList) -> bool:
        """Save sensor list to the file it was loaded from"""
        try:
            sensor_list.last_modified = datetime.now(timezone.utc)
            self._store.save(sensor_file, sensor_list)
            logger.info(
                f"[SensorManager] Saved {len(sensor_list.sensors)} sensors for {sensor_list.device_id}"
            )
            return True
        except Exception as e:
            logger.error(
                f"[SensorManager] Failed to save sensors for {sensor_list.device_id}: {e}"
            )
            return False

    def create_sensor(self, sensor: SensorDefinition) -> SensorDefinition:
        """
        Create a new sensor

        Args:
            sensor: Sensor definition (sensor_id will be generated if empty)

        Returns:
            Created sensor with generated ID

        Raises:
            ValueError: If sensor_id already exists
            EntryFileError: If the device's sensor file cannot be read
        """
        # Generate sensor ID if not provided
        if not sensor.sensor_id or sensor.sensor_id == "":
            sensor.sensor_id = self._generate_sensor_id(sensor.device_id)

        # Load existing sensors
        sensor_file = self._get_sensor_file(sensor.device_id)
        loaded = self._store.load(sensor_file, sensor.device_id)
        sensor_list = loaded.document

        # Check for duplicate ID
        if sensor.sensor_id in loaded.ids:
            raise ValueError(
                f"Sensor ID {sensor.sensor_id} already exists for device {sensor.device_id}"
            )

        # Set timestamps
        now = datetime.now(timezone.utc)
        sensor.created_at = now
        sensor.updated_at = now

        # Add to list
        sensor_list.sensors.append(sensor)

        # Save
        if not self._save_sensor_list(sensor_file, sensor_list):
            raise RuntimeError(f"Failed to save sensor {sensor.sensor_id}")

        logger.info(
            f"[SensorManager] Created sensor {sensor.sensor_id} for device {sensor.device_id}"
        )
        return sensor

    def get_sensor(self, device_id: str, sensor_id: str) -> Optional[SensorDefinition]:
        """
        Get a specific sensor by ID

        Supports both network device_id and stable_device_id for lookup.
        First tries direct file, then searches all files for matching sensor_id.
        """
        # First try direct file load
        for sensor in self._read_sensors(self._get_sensor_file(device_id)):
            if sensor.sensor_id == sensor_id:
                return sensor

        # If not found, search all sensor files (handles stable_device_id queries)
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            for sensor in self._read_sensors(sensor_file):
                if sensor.sensor_id == sensor_id:
                    # Also check device_id or stable_device_id matches
                    if (
                        sensor.device_id == device_id
                        or sensor.stable_device_id == device_id
                    ):
                        return sensor

        return None

    def get_all_sensors(
        self, device_id: Optional[str] = None
    ) -> List[SensorDefinition]:
        """
        Get all sensors for a device (or all devices if device_id is None)

        Supports both network device_id (192.168.1.2:5555) and stable_device_id (c7028879b7a83aa7).
        This allows Android companion app to query using stable ID across IP/port changes.

        Args:
            device_id: Optional device ID filter. If None, returns all sensors across all devices.

        Returns:
            List of sensor definitions
        """
        # If no device_id, return all sensors from all devices
        if device_id is None:
            all_sensors = []
            for sensor_file in self.data_dir.glob("sensors_*.json"):
                all_sensors.extend(self._read_sensors(sensor_file))
            return all_sensors

        # Collect sensors from direct file AND other files with matching stable_device_id
        # This ensures we get all sensors regardless of whether they were created with
        # network device_id or stable device_id
        all_matching_sensors = []
        seen_sensor_ids = set()

        # First try direct file load (for network device_id)
        for sensor in self._read_sensors(self._get_sensor_file(device_id)):
            if sensor.sensor_id not in seen_sensor_ids:
                all_matching_sensors.append(sensor)
                seen_sensor_ids.add(sensor.sensor_id)

        # Also search all sensor files for sensors matching device_id or stable_device_id
        # This handles queries with stable device ID and finds sensors in other files
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            # Check each sensor's device_id and stable_device_id
            for sensor in self._read_sensors(sensor_file):
                if sensor.sensor_id not in seen_sensor_ids:
                    if (
                        sensor.device_id == device_id
                        or sensor.stable_device_id == device_id
                    ):
                        all_matching_sensors.append(sensor)
                        seen_sensor_ids.add(sensor.sensor_id)

        return all_matching_sensors

    def load_device_sensors(
        self, device_id: str
    ) -> Tuple[List[SensorDefinition], List[InvalidEntry]]:
        """
        A device's sensors and the invalid entries of its sensor file.

        Unlike get_all_sensors, this does not pass off an unreadable file as a
        device without sensors.

        Raises:
            EntryFileError: If the device's sensor file cannot be read
        """
        loaded = self._store.load(self._get_sensor_file(device_id), device_id)

        # Sensors in other files can be listed under either of the device's IDs
        resolver = get_device_identity_resolver(str(self.data_dir))
        sensors = {}
        for any_id in (device_id, resolver.resolve_any_id(device_id)):
            for sensor in self.get_all_sensors(any_id):
                sensors.setdefault(sensor.sensor_id, sensor)
        return list(sensors.values()), loaded.invalid

    def is_sensor_id_used(self, sensor_id: str) -> bool:
        """
        Whether any device has this sensor ID, including in invalid entries.

        For a file that cannot be read, the ID counts as used if the file
        contains its text.
        """
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            try:
                if sensor_id in self._store.load(sensor_file, "").ids:
                    return True
            except EntryFileError:  # Already logged by the store
                try:
                    if sensor_id.encode("utf-8") in sensor_file.read_bytes():
                        return True
                except OSError:
                    return True  # Cannot tell, so do not risk a clash
        return False

    def remap_device_endpoint(
        self, stable_device_id: str, new_device_id: str
    ) -> List[SensorDefinition]:
        """
        Point a device's sensors at its current ip:port.

        After a port change (wireless debugging restart) or IP change, sensors
        keep the old ip:port in `device_id`, which feeds the MQTT `device_id`
        attribute. Rewrites `device_id` (and the file's list-level device_id)
        for sensors whose stable_device_id matches and whose device_id is a
        different ip:port. stable_device_id, topics and files are unchanged.

        Returns:
            The updated sensors
        """
        if not stable_device_id or not new_device_id:
            return []

        updated: List[SensorDefinition] = []
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            try:
                sensor_list = self._store.load(sensor_file, "").document
            except EntryFileError:
                continue  # Already logged by the store

            old_ids = set()
            for sensor in sensor_list.sensors:
                if (
                    sensor.stable_device_id == stable_device_id
                    and ":" in (sensor.device_id or "")
                    and sensor.device_id != new_device_id
                ):
                    old_ids.add(sensor.device_id)
                    sensor.device_id = new_device_id
                    updated.append(sensor)
            if not old_ids:
                continue
            if sensor_list.device_id in old_ids:
                sensor_list.device_id = new_device_id

            if self._save_sensor_list(sensor_file, sensor_list):
                logger.info(
                    f"[SensorManager] Remapped sensors in {sensor_file.name}: "
                    f"{sorted(old_ids)} -> {new_device_id}"
                )

        return updated

    def update_sensor(self, sensor: SensorDefinition) -> SensorDefinition:
        """
        Update an existing sensor

        Args:
            sensor: Updated sensor definition

        Returns:
            Updated sensor

        Raises:
            ValueError: If sensor doesn't exist
            EntryFileError: If the device's sensor file cannot be read
        """
        sensor_file = self._get_sensor_file(sensor.device_id)
        sensor_list = self._store.load(sensor_file, sensor.device_id).document

        # Find and update sensor
        found = False
        for i, s in enumerate(sensor_list.sensors):
            if s.sensor_id == sensor.sensor_id:
                sensor.updated_at = datetime.now(timezone.utc)
                sensor_list.sensors[i] = sensor
                found = True
                break

        if not found:
            raise ValueError(
                f"Sensor {sensor.sensor_id} not found for device {sensor.device_id}"
            )

        # Save
        if not self._save_sensor_list(sensor_file, sensor_list):
            raise RuntimeError(f"Failed to update sensor {sensor.sensor_id}")

        logger.info(f"[SensorManager] Updated sensor {sensor.sensor_id}")
        return sensor

    def delete_sensor(self, device_id: str, sensor_id: str) -> bool:
        """
        Delete a sensor

        Supports both network device_id and stable_device_id for lookup.
        First tries direct file, then searches all files for matching sensor_id.

        Args:
            device_id: Device ID (network or stable)
            sensor_id: Sensor ID

        Returns:
            True if deleted, False if not found
        """
        # First try direct file load
        direct_file = self._get_sensor_file(device_id)
        if self._delete_from_file(direct_file, lambda s: s.sensor_id == sensor_id):
            logger.info(f"[SensorManager] Deleted sensor {sensor_id}")
            return True

        # If not found in direct file, search all sensor files
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            if self._delete_from_file(
                sensor_file,
                lambda s: s.sensor_id == sensor_id
                and device_id in (s.device_id, s.stable_device_id),
            ):
                logger.info(
                    f"[SensorManager] Deleted sensor {sensor_id} from {sensor_file.name}"
                )
                return True

        logger.warning(f"[SensorManager] Sensor {sensor_id} not found for deletion")
        return False

    def _delete_from_file(
        self, sensor_file: Path, matches: Callable[[SensorDefinition], bool]
    ) -> bool:
        """Remove matching sensors from one file; False if there were none"""
        try:
            sensor_list = self._store.load(sensor_file, "").document
        except EntryFileError:
            return False  # Already logged by the store

        kept = [s for s in sensor_list.sensors if not matches(s)]
        if len(kept) == len(sensor_list.sensors):
            return False

        sensor_list.sensors = kept
        if not self._save_sensor_list(sensor_file, sensor_list):
            raise RuntimeError(f"Failed to delete sensor from {sensor_file.name}")
        return True

    def delete_all_sensors(self, device_id: str) -> int:
        """
        Delete all sensors for a device (entries that are invalid are kept)

        Returns:
            Number of sensors deleted

        Raises:
            EntryFileError: If the device's sensor file cannot be read
        """
        sensor_file = self._get_sensor_file(device_id)
        sensor_list = self._store.load(sensor_file, device_id).document
        count = len(sensor_list.sensors)

        sensor_list.sensors = []
        if not self._save_sensor_list(sensor_file, sensor_list):
            raise RuntimeError(f"Failed to delete sensors for {device_id}")

        logger.info(f"[SensorManager] Deleted {count} sensors for device {device_id}")
        return count

    def get_device_list(self) -> List[str]:
        """Get list of all device IDs with sensors"""
        devices = []
        for sensor_file in self.data_dir.glob("sensors_*.json"):
            try:
                with open(sensor_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    devices.append(data.get("device_id"))
            except Exception as e:
                logger.error(f"[SensorManager] Failed to read {sensor_file}: {e}")
        return devices

    def export_sensors(self, device_id: str) -> Dict:
        """
        Export all sensors for a device as JSON

        Raises:
            EntryFileError: If the device's sensor file cannot be read
        """
        sensor_file = self._get_sensor_file(device_id)
        sensor_list = self._store.load(sensor_file, device_id).document
        return sensor_list.model_dump(mode="json")

    def import_sensors(
        self, data: Dict, device_id: Optional[str] = None, replace: bool = False
    ) -> int:
        """
        Import sensors from JSON data

        Args:
            data: SensorList JSON data
            device_id: Override device_id (if None, use device_id from data)
            replace: If True, replace existing sensors; if False, merge

        Returns:
            Number of sensors imported
        """
        try:
            imported_list = SensorList(**data)

            # Override device_id if provided
            if device_id:
                imported_list.device_id = device_id
                for sensor in imported_list.sensors:
                    sensor.device_id = device_id

            # Raises if the current file cannot be read
            sensor_file = self._get_sensor_file(imported_list.device_id)
            loaded = self._store.load(sensor_file, imported_list.device_id)

            if replace:
                # Replace all sensors (entries that are invalid are kept)
                result_list = imported_list
                count = len(imported_list.sensors)
            else:
                # Merge with existing sensors
                result_list = loaded.document

                # Add new sensors (skip duplicates)
                existing_ids = loaded.ids
                added = 0
                for sensor in imported_list.sensors:
                    if sensor.sensor_id not in existing_ids:
                        result_list.sensors.append(sensor)
                        added += 1

                count = added

            if not self._save_sensor_list(sensor_file, result_list):
                raise RuntimeError(f"could not save {sensor_file.name}")

            logger.info(
                f"[SensorManager] Imported {count} sensors for device {imported_list.device_id}"
            )
            return count

        except Exception as e:
            logger.error(f"[SensorManager] Failed to import sensors: {e}")
            raise ValueError(f"Invalid sensor data: {e}")

    def _generate_sensor_id(self, device_id: str) -> str:
        """
        Generate unique sensor ID.

        Uses stable_device_id (hardware serial) prefix for persistence
        across wireless debugging port changes.
        """
        resolver = get_device_identity_resolver(str(self.data_dir))
        safe_device_id = resolver.sanitize_for_filename(device_id)
        unique_id = str(uuid.uuid4())[:8]
        return f"{safe_device_id}_sensor_{unique_id}"
