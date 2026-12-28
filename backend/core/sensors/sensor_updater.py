"""
Sensor Updater for Visual Mapper
Manages background tasks that periodically update sensor values from device screenshots
"""

import asyncio
import logging
from typing import Dict, Set, Optional
from datetime import datetime

from core.adb.adb_bridge import ADBBridge
from .sensor_manager import SensorManager
from .text_extractor import TextExtractor
from core.mqtt.mqtt_manager import MQTTManager
from services.sensor_publish import sensor_attributes
from . import age_labels, freshness, source_time
from utils import anchored_selector, element_matcher

logger = logging.getLogger(__name__)

# Import flow_manager for checking if device has flows
# We use TYPE_CHECKING to avoid circular imports
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from core.flows.flow_manager import FlowManager


class SensorUpdater:
    """
    Manages sensor update loops for all devices
    Each device has its own background task that:
    1. Captures screenshot periodically
    2. Extracts UI elements
    3. Updates all enabled sensors for that device
    4. Publishes to MQTT
    """

    def __init__(
        self,
        adb_bridge: ADBBridge,
        sensor_manager: SensorManager,
        mqtt_manager: MQTTManager,
        flow_manager: "FlowManager" = None,
    ):
        self.adb_bridge = adb_bridge
        self.sensor_manager = sensor_manager
        self.mqtt_manager = mqtt_manager
        self.flow_manager = flow_manager  # Used to check if device has flows
        # Initialize text extractor for sensor value extraction
        self.text_extractor = TextExtractor()

        # Track running update tasks per device
        self._update_tasks: Dict[str, asyncio.Task] = {}
        self._running_devices: Set[str] = set()
        self._paused_devices: Set[str] = (
            set()
        )  # NEW: Devices with paused sensor updates

        logger.info("[SensorUpdater] Initialized")

    def set_flow_manager(self, flow_manager: "FlowManager"):
        """Set flow manager after initialization (to avoid circular imports)"""
        self.flow_manager = flow_manager
        logger.info("[SensorUpdater] FlowManager configured")

    def _get_stable_device_id(self, device_id: str) -> Optional[str]:
        """
        Get stable_device_id from sensors for this device.
        Returns the stable_device_id if any sensor has it, else None.
        """
        sensors = self.sensor_manager.get_all_sensors(device_id)
        for sensor in sensors:
            if sensor.stable_device_id:
                return sensor.stable_device_id
        return None

    async def start_device_updates(self, device_id: str) -> bool:
        """Start sensor update loop for a device"""
        if device_id in self._running_devices:
            logger.warning(
                f"[SensorUpdater] Update loop already running for {device_id}"
            )
            return False

        try:
            # Get stable_device_id from sensors if available (survives IP/port changes)
            stable_device_id = self._get_stable_device_id(device_id)

            # Publish device online status
            await self.mqtt_manager.publish_availability(
                device_id, online=True, stable_device_id=stable_device_id
            )

            # Start background task
            task = asyncio.create_task(self._device_update_loop(device_id))
            self._update_tasks[device_id] = task
            self._running_devices.add(device_id)

            logger.info(f"[SensorUpdater] Started update loop for {device_id}")
            return True

        except Exception as e:
            logger.error(
                f"[SensorUpdater] Failed to start updates for {device_id}: {e}"
            )
            return False

    async def stop_device_updates(self, device_id: str) -> bool:
        """Stop sensor update loop for a device"""
        if device_id not in self._running_devices:
            logger.warning(f"[SensorUpdater] No update loop running for {device_id}")
            return False

        try:
            # Cancel task
            task = self._update_tasks.get(device_id)
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            # Cleanup
            self._update_tasks.pop(device_id, None)
            self._running_devices.discard(device_id)

            # Get stable_device_id from sensors if available
            stable_device_id = self._get_stable_device_id(device_id)

            # Publish device offline status
            await self.mqtt_manager.publish_availability(
                device_id, online=False, stable_device_id=stable_device_id
            )

            logger.info(f"[SensorUpdater] Stopped update loop for {device_id}")
            return True

        except Exception as e:
            logger.error(f"[SensorUpdater] Failed to stop updates for {device_id}: {e}")
            return False

    async def restart_device_updates(self, device_id: str) -> bool:
        """Restart sensor update loop for a device"""
        await self.stop_device_updates(device_id)
        await asyncio.sleep(1)  # Brief delay
        return await self.start_device_updates(device_id)

    async def stop_all_updates(self):
        """Stop all sensor update loops"""
        logger.info("[SensorUpdater] Stopping all update loops...")
        for device_id in list(self._running_devices):
            await self.stop_device_updates(device_id)

    def is_running(self, device_id: str) -> bool:
        """Check if update loop is running for device"""
        return device_id in self._running_devices

    def get_running_devices(self) -> Set[str]:
        """Get set of devices with running update loops"""
        return self._running_devices.copy()

    def pause_device_updates(self, device_id: str) -> bool:
        """
        Pause sensor updates for a device (loop keeps running but skips cycles)
        Used during wizard editing and live streaming to avoid ADB contention
        """
        if device_id not in self._running_devices:
            logger.warning(
                f"[SensorUpdater] Cannot pause - no update loop running for {device_id}"
            )
            return False

        self._paused_devices.add(device_id)
        logger.info(f"[SensorUpdater] Paused sensor updates for {device_id}")
        return True

    def resume_device_updates(self, device_id: str) -> bool:
        """Resume sensor updates for a device"""
        if device_id not in self._paused_devices:
            logger.debug(f"[SensorUpdater] Device {device_id} was not paused")
            return False

        self._paused_devices.discard(device_id)
        logger.info(f"[SensorUpdater] Resumed sensor updates for {device_id}")
        return True

    def is_paused(self, device_id: str) -> bool:
        """Check if sensor updates are paused for device"""
        return device_id in self._paused_devices

    def get_paused_devices(self) -> Set[str]:
        """Get set of devices with paused sensor updates"""
        return self._paused_devices.copy()

    def _device_has_enabled_flows(self, device_id: str) -> bool:
        """
        Check if device has any enabled flows.
        If so, SensorUpdater should NOT run - let FlowScheduler handle sensor updates.
        """
        if not self.flow_manager:
            return False

        try:
            flows = self.flow_manager.get_device_flows(device_id)
            enabled_flows = [f for f in flows if f.enabled]
            return len(enabled_flows) > 0
        except Exception as e:
            logger.warning(f"[SensorUpdater] Error checking flows for {device_id}: {e}")
            return False

    async def _device_update_loop(self, device_id: str):
        """
        Main update loop for a device
        Runs indefinitely until cancelled

        NOTE: If device has enabled flows, this loop will skip updates and let
        FlowScheduler handle sensor updates instead. This prevents ADB contention.
        """
        logger.info(f"[SensorUpdater] Update loop started for {device_id}")

        while True:
            try:
                # Check if updates are paused (during wizard editing or streaming)
                if device_id in self._paused_devices:
                    await asyncio.sleep(1)  # Check again in 1 second
                    continue

                # IMPORTANT: Skip if device has enabled flows
                # FlowScheduler handles sensor updates for devices with flows
                if self._device_has_enabled_flows(device_id):
                    logger.debug(
                        f"[SensorUpdater] Skipping {device_id} - device has enabled flows (FlowScheduler handles updates)"
                    )
                    await asyncio.sleep(30)  # Check again in 30s in case flows are disabled
                    continue

                # Load enabled sensors for this device
                sensors = self.sensor_manager.get_all_sensors(device_id)
                enabled_sensors = [s for s in sensors if s.enabled]

                if not enabled_sensors:
                    logger.debug(
                        f"[SensorUpdater] No enabled sensors for {device_id}, waiting..."
                    )
                    await asyncio.sleep(30)  # Check every 30s if sensors are added
                    continue

                # Find minimum update interval
                min_interval = min(s.update_interval_seconds for s in enabled_sensors)
                logger.debug(
                    f"[SensorUpdater] {device_id}: {len(enabled_sensors)} enabled sensors, update interval={min_interval}s"
                )

                # Capture screenshot
                try:
                    screenshot_bytes = await self.adb_bridge.capture_screenshot(
                        device_id
                    )
                    logger.debug(
                        f"[SensorUpdater] {device_id}: Screenshot captured ({len(screenshot_bytes)} bytes)"
                    )
                except Exception as e:
                    logger.error(
                        f"[SensorUpdater] {device_id}: Failed to capture screenshot: {e}"
                    )
                    await asyncio.sleep(min_interval)
                    continue

                # Extract UI elements (bounds_only=True for 30-40% faster parsing).
                # An age label (#26) can be a content_desc, which needs the full dump.
                # It counts from the moment of the dump, so not a cached one either.
                # The same goes for sensors found by content_desc (#27).
                needs_full_dump = any(
                    source_time.uses_label(s)
                    or element_matcher.sensor_uses_content_desc(s)
                    for s in enabled_sensors
                )
                try:
                    snapshot_time = freshness.utcnow()
                    ui_elements = await self.adb_bridge.get_ui_elements(
                        device_id,
                        force_refresh=needs_full_dump,
                        bounds_only=not needs_full_dump,
                    )
                    logger.debug(
                        f"[SensorUpdater] {device_id}: Extracted {len(ui_elements)} UI elements (fast mode)"
                    )
                except Exception as e:
                    logger.error(
                        f"[SensorUpdater] {device_id}: Failed to extract UI elements: {e}"
                    )
                    await asyncio.sleep(min_interval)
                    continue

                # Update each sensor
                for sensor in enabled_sensors:
                    try:
                        await self._update_sensor(
                            sensor, screenshot_bytes, ui_elements, snapshot_time
                        )
                    except Exception as e:
                        logger.error(
                            f"[SensorUpdater] {device_id}: Failed to update sensor {sensor.sensor_id}: {e}"
                        )
                        # Continue with other sensors even if one fails

                # Wait until next update
                await asyncio.sleep(min_interval)

            except asyncio.CancelledError:
                logger.info(f"[SensorUpdater] Update loop cancelled for {device_id}")
                raise
            except Exception as e:
                logger.error(
                    f"[SensorUpdater] Unexpected error in update loop for {device_id}: {e}"
                )
                await asyncio.sleep(30)  # Wait before retrying

    async def _record_failed_read(self, sensor, reason: str) -> None:
        """Freshness (#26): keep the last good value, record the failed read."""
        if not freshness.record_failure(sensor, reason):
            return
        self.sensor_manager.update_sensor(sensor)
        await self.mqtt_manager.publish_attributes(sensor, sensor_attributes(sensor))

    async def _update_sensor(
        self, sensor, screenshot_bytes, ui_elements, snapshot_time=None
    ):
        """Update a single sensor and publish to MQTT"""
        used_fallback = False
        try:
            # Extract value based on sensor source type
            if sensor.source.source_type == "element":
                # Extract text from element
                anchored = getattr(sensor.source, "anchored", None)
                desc_spec = element_matcher.source_spec(sensor.source)
                if anchored:
                    # #27: never fall back to a resource_id guess
                    resolved = anchored_selector.resolve(ui_elements or [], anchored)
                    element = (
                        {**resolved.element, "text": resolved.text}
                        if resolved.found
                        else None
                    )
                    if not resolved.found:
                        logger.debug(
                            f"[SensorUpdater] Anchored selector for {sensor.sensor_id}: {resolved.error}"
                        )
                elif desc_spec:
                    # #27: one match or none, no resource_id guess either
                    found, reason = element_matcher.find_unique(ui_elements, desc_spec)
                    element = (
                        {**found, "text": anchored_selector.element_text(found)}
                        if found
                        else None
                    )
                    if reason:
                        logger.debug(
                            f"[SensorUpdater] content_desc for {sensor.sensor_id}: {reason}"
                        )
                else:
                    element = next(
                        (
                            el
                            for el in ui_elements
                            if el.get("resource_id") == sensor.source.element_resource_id
                        ),
                        None,
                    )
                if not element:
                    # Use DEBUG level - this is expected when screen is off or app isn't on right screen
                    logger.debug(
                        f"[SensorUpdater] Element not found for sensor {sensor.sensor_id}"
                    )
                    # Use fallback value if configured
                    if sensor.extraction_rule.fallback_value:
                        extracted_value = sensor.extraction_rule.fallback_value
                        used_fallback = True
                    else:
                        await self._record_failed_read(
                            sensor, freshness.REASON_NOT_FOUND
                        )
                        return  # Skip update

                else:
                    # Get text from element
                    source_text = element.get("text", "")
                    if not source_text:
                        logger.warning(
                            f"[SensorUpdater] No text in element for sensor {sensor.sensor_id}"
                        )
                        if sensor.extraction_rule.fallback_value:
                            extracted_value = sensor.extraction_rule.fallback_value
                            used_fallback = True
                        else:
                            await self._record_failed_read(
                                sensor, freshness.REASON_EMPTY
                            )
                            return
                    else:
                        # Apply extraction rules (only to real text; before, an
                        # empty element overwrote the fallback with extract(""))
                        (
                            extracted_value,
                            used_fallback,
                        ) = self.text_extractor.extract_outcome(
                            source_text, sensor.extraction_rule
                        )
                        if extracted_value is None or (
                            isinstance(extracted_value, str)
                            and not extracted_value.strip()
                        ):
                            await self._record_failed_read(
                                sensor, freshness.REASON_EMPTY
                            )
                            return

            else:
                logger.warning(
                    f"[SensorUpdater] Unsupported source type: {sensor.source.source_type}"
                )
                return

            # Tracked sensors (#26): a fallback is a failed read, not published
            if used_fallback and freshness.is_tracked(sensor):
                await self._record_failed_read(sensor, freshness.REASON_FALLBACK)
                return

            # Publish to MQTT
            capture_time = freshness.utcnow()
            freshness.record_success(sensor, now=capture_time, value=extracted_value)
            source_time.record_from_label(
                sensor, ui_elements, snapshot_time or capture_time
            )
            if age_labels.uses_link(sensor):  # Only known within a flow run
                freshness.record_source(sensor, None, None)
            attributes = {
                "last_updated": datetime.now().isoformat(),
                "source_element": sensor.source.element_resource_id,
                "extraction_method": sensor.extraction_rule.method,
                "device_id": sensor.device_id,
            }
            attributes.update(freshness.freshness_attributes(sensor))

            await self.mqtt_manager.publish_sensor_update(
                sensor, str(extracted_value), attributes
            )

            # Update sensor's current_value and last_updated in memory (for API)
            sensor.current_value = str(extracted_value)
            sensor.last_updated = capture_time
            self.sensor_manager.update_sensor(sensor)

            logger.debug(
                f"[SensorUpdater] Updated {sensor.sensor_id}: {extracted_value}"
            )

        except Exception as e:
            logger.error(
                f"[SensorUpdater] Failed to update sensor {sensor.sensor_id}: {e}"
            )
            try:
                await self._record_failed_read(
                    sensor, f"{freshness.REASON_EXTRACTION_ERROR}: {e}"
                )
            except Exception as record_err:
                logger.debug(f"[SensorUpdater] Could not record failure: {record_err}")
            raise
