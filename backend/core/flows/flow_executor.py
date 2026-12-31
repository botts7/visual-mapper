"""
Visual Mapper - Flow Executor (Phase 8)
Unified execution engine for sensor collection flows
"""

import logging
import asyncio
import dataclasses
import time
import uuid
import os
from pathlib import Path
from typing import Dict, Any, List, Optional, TYPE_CHECKING
from datetime import datetime, timezone
from PIL import Image
import io

if TYPE_CHECKING:
    from .flow_consolidation import ConsolidationGroup

from .flow_models import (
    SensorCollectionFlow,
    FlowStep,
    FlowStepType,
    FlowExecutionResult,
    StepResult,
)
from utils.element_finder import SmartElementFinder, ElementMatch
from utils import anchored_selector, element_matcher, reading_check, strict_tap
from utils.device_security import DeviceSecurityManager, LockStrategy
from utils.error_handler import classify_error, get_error_with_hint
from . import learned_path, sensor_due
from .flow_execution_history import (
    FlowExecutionHistory,
    FlowExecutionLog,
    FlowStepLog,
    due_details,
)
from core.navigation_manager import NavigationManager
from ml_components.navigation_models import TransitionAction
from core.sensors import age_labels, freshness, source_time
from services.sensor_publish import sensor_attributes

logger = logging.getLogger(__name__)


class FlowExecutor:
    """
    Unified execution engine for sensor collection flows
    Executes all flow step types with retry logic and error recovery
    """

    def __init__(
        self,
        adb_bridge,
        sensor_manager,
        text_extractor,
        mqtt_manager,
        flow_manager,
        screenshot_stitcher,
        performance_monitor=None,
        execution_history=None,
        navigation_manager=None,
        action_manager=None,
        action_executor=None,
    ):
        """
        Initialize flow executor

        Args:
            adb_bridge: ADB bridge for device communication
            sensor_manager: Sensor manager for sensor CRUD
            text_extractor: Text extraction engine
            mqtt_manager: MQTT manager for publishing
            flow_manager: Flow manager for updating flow state
            screenshot_stitcher: Screenshot stitcher for scroll capture
            performance_monitor: Optional PerformanceMonitor for metrics tracking
            execution_history: Optional FlowExecutionHistory for detailed logging
            navigation_manager: Optional NavigationManager for smart screen navigation
            action_manager: Optional ActionManager for action lookup
            action_executor: Optional ActionExecutor for action execution
        """
        self.adb_bridge = adb_bridge
        self.sensor_manager = sensor_manager
        self.text_extractor = text_extractor
        self.mqtt_manager = mqtt_manager
        self.flow_manager = flow_manager
        self.screenshot_stitcher = screenshot_stitcher
        self.performance_monitor = performance_monitor
        self.execution_history = execution_history or FlowExecutionHistory()
        self.element_finder = SmartElementFinder()
        # Use same DATA_DIR as main.py for security configs
        data_dir = Path(os.getenv("DATA_DIR", "./data"))
        self.security_manager = DeviceSecurityManager(data_dir=str(data_dir))
        self.navigation_manager = navigation_manager or NavigationManager()
        self.action_manager = action_manager
        self.action_executor = action_executor

        # Step type to handler mapping
        self.step_handlers = {
            FlowStepType.LAUNCH_APP: self._execute_guarded_launch_app,
            FlowStepType.WAIT: self._execute_wait,
            FlowStepType.TAP: self._execute_tap,
            FlowStepType.SWIPE: self._execute_swipe,
            FlowStepType.TEXT: self._execute_text,
            FlowStepType.KEYEVENT: self._execute_keyevent,
            FlowStepType.CAPTURE_SENSORS: self._execute_capture_sensors,
            FlowStepType.VALIDATE_SCREEN: self._execute_validate_screen,
            FlowStepType.GO_HOME: self._execute_go_home,
            FlowStepType.GO_BACK: self._execute_go_back,
            FlowStepType.CONDITIONAL: self._execute_conditional,
            FlowStepType.PULL_REFRESH: self._execute_pull_refresh,
            FlowStepType.RESTART_APP: self._execute_restart_app,
            FlowStepType.STITCH_CAPTURE: self._execute_stitch_capture,
            FlowStepType.SCREENSHOT: self._execute_screenshot,
            # Screen power control (headless mode)
            FlowStepType.WAKE_SCREEN: self._execute_wake_screen,
            FlowStepType.SLEEP_SCREEN: self._execute_sleep_screen,
            FlowStepType.ENSURE_SCREEN_ON: self._execute_ensure_screen_on,
            # Phase 9: Advanced flow control
            FlowStepType.LOOP: self._execute_loop,
            FlowStepType.SET_VARIABLE: self._execute_set_variable,
            FlowStepType.INCREMENT: self._execute_increment,
            FlowStepType.BREAK_LOOP: self._execute_break_loop,
            FlowStepType.CONTINUE_LOOP: self._execute_continue_loop,
            # Action execution
            FlowStepType.EXECUTE_ACTION: self._execute_action,
            FlowStepType.COMPARE_SENSORS: self._execute_compare_sensors,
        }

        # Variable context for flow execution (Phase 9)
        self._variable_context: Dict[str, Any] = {}

        # Session cache for runtime deduplication
        # Prevents redundant sensor captures within the same execution cycle
        self._session_captured_sensors: Dict[str, Any] = {}

        # Track sensors skipped due to interval (for logging)
        self._sensors_skipped_by_interval: Dict[str, float] = {}

        logger.info("[FlowExecutor] Initialized")

    def _set_error_with_hint(
        self, result: FlowExecutionResult, error_message: str
    ) -> None:
        """
        Set error message on result with automatic hint classification.

        Args:
            result: The FlowExecutionResult to update
            error_message: The error message
        """
        result.error_message = error_message
        # Classify error and get hint
        error_type = classify_error(error_message)
        if error_type:
            hint_info = get_error_with_hint(error_type, error_message)
            result.error_hint = hint_info.get("hint", "")

    def _analyze_skippable_steps(
        self, flow: SensorCollectionFlow, intervals=None
    ) -> set[int]:
        """
        Pre-analyze flow to determine which steps can be skipped based on sensor intervals.

        Returns a set of step indices that can be skipped.

        Logic:
        - Find each capture_sensors step
        - Check if ALL sensors in that step can be skipped (not due for update)
        - If yes, also mark preceding navigation steps (tap, swipe) as skippable
          (up to the previous capture_sensors or launch_app step)
        """
        skippable_steps = set()
        if strict_tap.contains_strict_tap(flow.steps):
            # A strict tap (#27) is there for its effect, and needs the steps
            # that lead to its screen. Skipping any would report false success.
            return skippable_steps
        if reading_check.contains_comparison(flow.steps):
            # Only readings from the same run can be compared (#27)
            return skippable_steps
        device_id = flow.device_id
        intervals = intervals or sensor_due.RunIntervals([flow])
        needed_labels = self._needed_age_labels(device_id, flow.steps, intervals)

        # Navigation step types that can be skipped if their target capture is skippable
        nav_step_types = {"tap", "swipe", "wait"}

        # Find all capture_sensors steps and check if they can be skipped
        for i, step in enumerate(flow.steps):
            if step.step_type != "capture_sensors":
                continue

            if not step.sensor_ids:
                continue

            # Check if ALL sensors in this step can be skipped
            all_skippable = True
            for sensor_id in step.sensor_ids:
                sensor = self.sensor_manager.get_sensor(device_id, sensor_id)
                if not sensor:
                    sensor = self._find_sensor_by_stable_id(device_id, sensor_id)

                needs_update, _ = self._sensor_needs_update(
                    sensor, device_id, sensor_id, intervals
                )
                if needs_update or sensor_id in needed_labels:
                    all_skippable = False
                    break

            if not all_skippable:
                continue

            # This capture_sensors step can be skipped
            skippable_steps.add(i)

            # Walk backwards to find navigation steps leading to this capture
            # Stop at: another capture_sensors, launch_app, restart_app, or start of flow
            j = i - 1
            while j >= 0:
                prev_step = flow.steps[j]
                prev_type = prev_step.step_type

                # Stop at boundary steps
                if prev_type in {"capture_sensors", "launch_app", "restart_app", "go_home"}:
                    break

                # Mark navigation steps as skippable
                if prev_type in nav_step_types:
                    skippable_steps.add(j)

                j -= 1

        return skippable_steps

    def _calculate_dynamic_timeout(self, flow: SensorCollectionFlow) -> int:
        """
        Calculate a dynamic timeout based on flow complexity.

        Returns the recommended minimum timeout in seconds.

        Formula:
        - Base: 30 seconds (app launch, setup)
        - Per navigation step (tap, swipe, wait): +2 seconds
        - Per capture_sensors step: +5 seconds (screenshot + UI dump + extraction)
        - Per sensor in capture steps: +1 second

        The returned value is the MINIMUM recommended timeout.
        If flow.flow_timeout is higher, we use the configured value.
        """
        return self._estimate_run_seconds(flow.steps)

    @staticmethod
    def _estimate_run_seconds(steps) -> int:
        """See _calculate_dynamic_timeout()."""
        base_timeout = 30
        nav_time = 0
        capture_time = 0

        for step in steps:
            step_type = step.step_type
            if step_type in {"tap", "swipe", "wait", "go_back", "go_home"}:
                nav_time += 2
            elif step_type == "capture_sensors":
                capture_time += 5
                # Add time per sensor
                if step.sensor_ids:
                    capture_time += len(step.sensor_ids) * 1
            elif step_type in {"launch_app", "restart_app"}:
                nav_time += 5  # App launch takes longer
            elif step_type == "compare_sensors":
                nav_time += 5 * len(step.reread_steps or [])
            else:
                nav_time += 1  # Other steps

        calculated = base_timeout + nav_time + capture_time
        return calculated

    async def auto_unlock_if_needed(self, device_id: str) -> dict:
        """
        Unified device unlock method with retry logic and debounce protection.

        This method is called by both FlowService (on-demand execution) and
        FlowScheduler (periodic execution) to ensure consistent unlock behavior.

        Features:
        - Debounce: Prevents rapid unlock attempts (5 second minimum between attempts)
        - Retry: Up to 3 unlock attempts with progressive delays (2s, 3s, 4s)
        - Cooldown check: Respects device lockout cooldown from ADB bridge
        - Swipe + PIN: Tries swipe first, then PIN if AUTO_UNLOCK configured

        Returns dict with:
        - success: True if device is ready (unlocked or successfully unlocked)
        - error: Error message if unlock failed (only present if success=False)
        - reason: Reason code (only present if success=False)
        """
        from utils.device_security import LockStrategy

        MAX_UNLOCK_ATTEMPTS = 3
        RETRY_DELAYS = [2.0, 3.0, 4.0]

        # Check unlock cooldown (prevents device lockout)
        unlock_status = self.adb_bridge.get_unlock_status(device_id)
        if unlock_status.get("in_cooldown"):
            cooldown_remaining = unlock_status.get("cooldown_remaining_seconds", 0)
            logger.warning(
                f"[FlowExecutor] Device {device_id} in unlock cooldown ({cooldown_remaining:.0f}s remaining)"
            )
            return {
                "success": False,
                "error": f"Device is in unlock cooldown ({int(cooldown_remaining)}s remaining). Too many failed unlock attempts.",
                "reason": "cooldown"
            }

        # Get security config (try both device_id and stable_device_id)
        security_config = self.security_manager.get_lock_config(device_id)
        logger.info(f"[FlowExecutor] Security config for {device_id}: {security_config is not None}")
        if not security_config:
            try:
                stable_id = await self.adb_bridge.get_device_serial(device_id)
                logger.info(f"[FlowExecutor] Trying stable_id lookup: {stable_id}")
                if stable_id and stable_id != device_id:
                    security_config = self.security_manager.get_lock_config(stable_id)
                    logger.info(f"[FlowExecutor] Security config via stable_id: {security_config is not None}")
            except Exception as e:
                logger.warning(f"[FlowExecutor] Could not get security config via stable_id: {e}")

        has_auto_unlock = (
            security_config
            and security_config.get("strategy") == LockStrategy.AUTO_UNLOCK.value
        )

        # Get passcode if AUTO_UNLOCK configured
        passcode = None
        if has_auto_unlock:
            passcode = self.security_manager.get_passcode(device_id)
            logger.info(f"[FlowExecutor] Passcode for {device_id}: {'found' if passcode else 'NOT FOUND'}")
            if not passcode:
                try:
                    stable_id = await self.adb_bridge.get_device_serial(device_id)
                    logger.info(f"[FlowExecutor] Trying passcode via stable_id: {stable_id}")
                    if stable_id and stable_id != device_id:
                        passcode = self.security_manager.get_passcode(stable_id)
                        logger.info(f"[FlowExecutor] Passcode via stable_id: {'found' if passcode else 'NOT FOUND'}")
                except Exception as e:
                    logger.warning(f"[FlowExecutor] Could not get passcode via stable_id: {e}")
        else:
            logger.info(f"[FlowExecutor] AUTO_UNLOCK not configured for {device_id}")

        # Unlock attempts with retry logic
        for attempt in range(MAX_UNLOCK_ATTEMPTS):
            # Check if device is locked
            is_locked = await self.adb_bridge.is_locked(device_id)
            if not is_locked:
                if attempt > 0:
                    logger.info(
                        f"[FlowExecutor] Device {device_id} unlocked after {attempt} attempts"
                    )
                else:
                    logger.debug(f"[FlowExecutor] Device {device_id} already unlocked")
                return {"success": True}

            # Log unlock attempt
            if attempt == 0:
                logger.info(f"[FlowExecutor] Device {device_id} is locked - attempting unlock")
            else:
                logger.info(
                    f"[FlowExecutor] Unlock attempt {attempt + 1}/{MAX_UNLOCK_ATTEMPTS} for {device_id}"
                )

            # No AUTO_UNLOCK passcode. The device may only *look* locked because the
            # screen is asleep (keyguard is reported while off; Samsung SCREEN_OFF
            # counts as locked). Wake it, re-check, then try the swipe /
            # dismiss-keyguard path before blaming a missing PIN. Always re-verify
            # with is_locked(); the configured strategy is never proof of unlocked.
            if attempt == 0 and not has_auto_unlock:
                strategy = (security_config or {}).get("strategy")
                manual_only = strategy == LockStrategy.MANUAL_ONLY.value
                try:
                    await self.adb_bridge.ensure_screen_on(device_id)
                    await asyncio.sleep(0.5)  # keyguard settles after wake
                    if not await self.adb_bridge.is_locked(device_id):
                        logger.info(f"[FlowExecutor] Device {device_id} ready after wake")
                        return {"success": True}
                    if not manual_only:
                        await self.adb_bridge.unlock_screen(device_id)
                        await asyncio.sleep(0.5)
                        if not await self.adb_bridge.is_locked(device_id):
                            logger.info(
                                f"[FlowExecutor] Device {device_id} unlocked via wake + swipe"
                            )
                            return {"success": True}
                except Exception as e:
                    logger.warning(f"[FlowExecutor] Wake/swipe for {device_id} failed: {e}")

                if manual_only:
                    logger.warning(
                        f"[FlowExecutor] Device {device_id} is locked (strategy=manual_only)"
                    )
                    return {
                        "success": False,
                        "error": "Device is locked and its unlock strategy is Manual Only. Unlock it on the device, or change Device Settings > Security.",
                        "reason": "manual_only"
                    }
                logger.warning(
                    f"[FlowExecutor] Device {device_id} still locked after wake + swipe, "
                    f"AUTO_UNLOCK not configured (strategy={strategy})"
                )
                return {
                    "success": False,
                    "error": "Device is still locked after waking and swiping, so it likely has a PIN, pattern or password. Go to Device Settings > Security and enable AUTO_UNLOCK with your passcode.",
                    "reason": "not_configured"
                }

            # If passcode is configured, try PIN unlock FIRST (faster than swipe attempts)
            # This matches the behavior of the "Test Unlock" button which works quickly
            if passcode:
                logger.info(f"[FlowExecutor] Attempting PIN unlock for {device_id}")
                try:
                    if await self.adb_bridge.unlock_device(device_id, passcode):
                        logger.info(f"[FlowExecutor] Device unlocked with PIN")
                        return {"success": True}
                except Exception as e:
                    logger.warning(f"[FlowExecutor] PIN unlock failed: {e}")

                # Check if we unlocked after PIN attempt
                if not await self.adb_bridge.is_locked(device_id):
                    logger.info(f"[FlowExecutor] Device {device_id} unlocked")
                    return {"success": True}
            else:
                # No passcode configured - try swipe-to-unlock
                try:
                    unlock_success = await self.adb_bridge.unlock_screen(device_id)
                    await asyncio.sleep(0.5)

                    if unlock_success and not await self.adb_bridge.is_locked(device_id):
                        logger.info(f"[FlowExecutor] Device unlocked via swipe")
                        return {"success": True}
                except Exception as e:
                    logger.warning(f"[FlowExecutor] Swipe unlock failed: {e}")

            # Wait before retry
            if attempt < MAX_UNLOCK_ATTEMPTS - 1:
                delay = RETRY_DELAYS[attempt]
                logger.debug(f"[FlowExecutor] Waiting {delay}s before retry...")
                await asyncio.sleep(delay)

        # All attempts failed
        logger.error(
            f"[FlowExecutor] Failed to unlock device {device_id} after {MAX_UNLOCK_ATTEMPTS} attempts"
        )
        return {
            "success": False,
            "error": f"Failed to unlock device after {MAX_UNLOCK_ATTEMPTS} attempts. Check that your PIN/passcode is correct in Device Settings > Security.",
            "reason": "unlock_failed"
        }

    def _needed_age_labels(
        self, device_id: str, steps, intervals, check=None
    ) -> set:
        """
        Sensors to read because one that is due links to their age label (#26).

        A sensor that becomes due while the flow runs counts too. It is read when
        its page comes up, and by then the label may be gone.
        """
        needed = set()
        run_seconds = self._estimate_run_seconds(steps)
        for sensor_id in reading_check.captured_ids(steps):
            try:
                sensor = self.sensor_manager.get_sensor(
                    device_id, sensor_id
                ) or self._find_sensor_by_stable_id(device_id, sensor_id)
            except Exception as e:  # The capture step reports it
                logger.debug(f"  Could not look up sensor {sensor_id}: {e}")
                continue
            if age_labels.uses_link(sensor) and (
                self._sensor_needs_update(sensor, device_id, sensor_id, intervals)[1]
                <= run_seconds
                or (check and check.involves(sensor_id))
            ):
                needed.add(sensor.source_time_sensor)
        return needed

    def _sensor_needs_update(
        self, sensor, device_id: str, sensor_id: str = "", intervals=None
    ) -> tuple[bool, float]:
        """
        (needs_update, seconds until it does), see sensor_due. A sensor can also
        become due during a long run.
        """
        seconds = sensor_due.seconds_until_due(sensor)
        if seconds <= 0 or (intervals and intervals.is_due(sensor_id, sensor)):
            return True, 0
        return False, seconds

    async def execute_flow(
        self,
        flow: SensorCollectionFlow,
        device_lock: Optional[asyncio.Lock] = None,
        learn_mode: bool = False,
        strict_mode: bool = False,
        repair_mode: bool = False,
        force_execute: bool = False,
        triggered_by: str = "scheduler",
    ) -> FlowExecutionResult:
        """
        Execute complete flow with configurable execution modes.

        Args:
            flow: Flow to execute
            device_lock: Optional device lock (from scheduler)
            learn_mode: If True, capture UI elements at each screen and update navigation graph.
                       Makes execution slower but improves future Smart Flow generation.
            strict_mode: If True, fail steps when navigation doesn't reach expected screen.
                        Default False maintains backward compatibility (warn but continue).
            repair_mode: If True, auto-update element bounds when drift is detected.
                        Fixes "Element moved Xpx" issues automatically.
            force_execute: If True, execute ALL steps regardless of sensor update intervals.
                          Useful for manual testing - bypasses "sensors not due" skip logic.
            triggered_by: Source that triggered the execution (scheduler, manual, api, test).

        Returns:
            FlowExecutionResult with success/failure details

        Process:
        1. Execute each step sequentially
        2. Retry failed steps if retry_on_failure=True
        3. Stop on error if stop_on_error=True
        4. Capture sensors at designated steps
        5. Publish to MQTT in real-time
        6. Update flow metrics
        7. (Learn Mode) Capture UI elements and update navigation graph
        8. (Strict Mode) Fail on navigation errors instead of continuing
        9. (Repair Mode) Auto-update drifted element bounds
        """
        start_time = time.time()
        result = FlowExecutionResult(
            flow_id=flow.flow_id,
            success=False,
            executed_steps=0,
            captured_sensors={},
            execution_time_ms=0,
            # Set execution mode flags
            strict_mode=strict_mode,
            repair_mode=repair_mode,
            force_execute=force_execute,
        )
        result.reading_check = reading_check.ReadingCheck.for_steps(flow.steps)
        result.intervals = sensor_due.RunIntervals([flow])
        result.age_labels = age_labels.AgeLabels(
            self._needed_age_labels(
                flow.device_id, flow.steps, result.intervals, result.reading_check
            )
        )
        planned_reads = self._plan_reads(flow.device_id, flow.steps, result)

        # Track learned screens if learn_mode is enabled
        learned_screens = []

        # Log enabled modes
        enabled_modes = []
        if learn_mode:
            enabled_modes.append("Learn")
        if strict_mode:
            enabled_modes.append("Strict")
        if repair_mode:
            enabled_modes.append("Repair")
        if force_execute:
            enabled_modes.append("Force")
        if enabled_modes:
            logger.info(f"[FlowExecutor] Execution modes: {', '.join(enabled_modes)}")

        # Create execution log for history tracking
        execution_log = FlowExecutionLog(
            execution_id=str(uuid.uuid4()),
            flow_id=flow.flow_id,
            device_id=flow.device_id,
            started_at=datetime.now().isoformat(),
            triggered_by=triggered_by,
            total_steps=len(flow.steps),
            steps=[],
        )

        # Clear variable context at start of each flow (Phase 9)
        self.clear_variable_context()

        # Clear session cache for this execution
        self._session_captured_sensors = {}

        # Pre-analyze flow for page-skipping optimization
        # This identifies steps that can be skipped because all sensors in them are not due for update
        # force_execute bypasses this optimization entirely
        if force_execute:
            skippable_steps = set()
            logger.info(f"[FlowExecutor] Force execute: ALL steps will run (ignoring sensor intervals)")
        else:
            skippable_steps = self._analyze_skippable_steps(flow, result.intervals)
            if skippable_steps:
                logger.info(f"[FlowExecutor] Page-skip optimization: {len(skippable_steps)} steps can be skipped (sensors not due)")

        # Dynamic timeout calculation - use the higher of configured or calculated minimum
        calculated_timeout = self._calculate_dynamic_timeout(flow)
        effective_timeout = max(flow.flow_timeout, calculated_timeout)
        if effective_timeout > flow.flow_timeout:
            logger.info(f"[FlowExecutor] Auto-adjusting timeout: {flow.flow_timeout}s -> {effective_timeout}s (based on {len(flow.steps)} steps)")
            # Not set on the flow: it is saved after the run, and a value over
            # the model's limit would make the saved flow invalid

        logger.info(f"[FlowExecutor] Starting flow {flow.flow_id} ({flow.name})")

        try:
            # Auto-wake screen if headless mode enabled
            if flow.auto_wake_before:
                logger.info(f"  [Headless] Auto-waking screen before flow")
                wake_success = await self.adb_bridge.ensure_screen_on(
                    flow.device_id, timeout_ms=flow.wake_timeout_ms
                )
                if not wake_success:
                    if flow.verify_screen_on:
                        self._set_error_with_hint(
                            result, "Failed to wake screen for headless execution"
                        )
                        logger.error(f"  [Headless] {result.error_message}")
                        result.execution_time_ms = int(
                            (time.time() - start_time) * 1000
                        )
                        return result
                    else:
                        logger.warning(
                            f"  [Headless] Screen wake failed, continuing anyway (verify_screen_on=False)"
                        )

            # Wait briefly for lock screen to stabilize after wake
            # (screen wakes first, then lock screen appears ~500ms later)
            await asyncio.sleep(0.5)

            # NOTE: Auto-unlock is now handled by FlowScheduler before calling execute_flow()
            # This ensures centralized lock management based on device security config (AUTO_UNLOCK strategy)

            # ========== ENSURE KNOWN STARTING POINT ==========
            # Go to home screen and relaunch app for consistent flow execution
            target_package = self._get_target_package(flow)
            first_expected_activity = self._get_first_expected_activity(flow)
            start_from_current = getattr(flow, "start_from_current_screen", False)

            # Check if first step is LAUNCH_APP
            first_step = flow.steps[0] if flow.steps else None
            first_step_is_launch = (
                first_step and first_step.step_type == FlowStepType.LAUNCH_APP
            )

            if start_from_current:
                logger.info(
                    "[FlowExecutor] start_from_current_screen enabled - skipping app reset"
                )
            elif first_step_is_launch:
                # First step is LAUNCH_APP - always reset app for consistent starting point
                if target_package:
                    try:
                        current_activity = await self.adb_bridge.get_current_activity(
                            flow.device_id
                        )
                        expected_activity = (
                            first_step.expected_activity or first_step.screen_activity
                        )

                        # Only skip reset if we have a SPECIFIC expected_activity AND we're already on it
                        if expected_activity and self._activity_matches(
                            current_activity, expected_activity
                        ):
                            logger.info(
                                f"[FlowExecutor] Already on exact expected screen ({expected_activity}) - skipping app reset"
                            )
                        else:
                            # Always reset to ensure clean start - app may be on different internal screen
                            logger.info(
                                "[FlowExecutor] Resetting app state before launch_app step for clean start"
                            )
                            reset_success = await self._reset_app_state(
                                flow.device_id, target_package
                            )
                            if not reset_success:
                                logger.warning(
                                    "[FlowExecutor] Failed to reset app state, continuing anyway..."
                                )
                    except Exception as e:
                        logger.debug(
                            f"[FlowExecutor] Could not check current state: {e}"
                        )
                        # Fall back to reset on error
                        reset_success = await self._reset_app_state(
                            flow.device_id, target_package
                        )
                else:
                    logger.debug(
                        "[FlowExecutor] No target package found, skipping app reset"
                    )
            elif target_package:
                logger.info(
                    f"[FlowExecutor] Ensuring known starting point for: {target_package}"
                )
                if first_expected_activity:
                    logger.info(
                        f"[FlowExecutor] First expected screen: {first_expected_activity.split('/')[-1] if '/' in first_expected_activity else first_expected_activity}"
                    )
                init_success = await self._ensure_known_starting_point(
                    flow.device_id, target_package, first_expected_activity, result
                )
                if not init_success:
                    # Steps must not run on another app's screen. A screen that is
                    # wrong inside the app is left to the step checks.
                    current = await self.adb_bridge.get_current_activity(flow.device_id)
                    if result.launch_failed and target_package not in (current or ""):
                        self._set_error_with_hint(
                            result, f"Launch failed: could not open {target_package}"
                        )
                        result.failed_step = 0
                    else:
                        result.launch_failed = False
                        logger.warning(
                            "[FlowExecutor] Failed to initialize starting point, continuing anyway..."
                        )
            else:
                logger.debug(
                    "[FlowExecutor] No target package found, skipping initialization"
                )
            # ==================================================

            # Track starting activity for backtrack
            starting_activity = None
            navigation_depth = 0  # Count of screen-changing taps
            if flow.backtrack_after:
                try:
                    starting_activity = await self.adb_bridge.get_current_activity(
                        flow.device_id
                    )
                    logger.debug(
                        f"[FlowExecutor] Tracking start activity for backtrack: {starting_activity}"
                    )
                except Exception as e:
                    logger.debug(f"[FlowExecutor] Could not get starting activity: {e}")

            # Execute steps sequentially
            for i, step in enumerate(flow.steps):
                if result.launch_failed:  # The app did not open
                    break

                # Timeout check
                elapsed = time.time() - start_time
                if elapsed > effective_timeout:
                    self._set_error_with_hint(
                        result, f"Flow timeout after {elapsed:.1f}s (limit: {effective_timeout}s)"
                    )
                    result.failed_step = i
                    logger.warning(f"  {result.error_message}")
                    break

                # Page-skip optimization: skip steps that lead to sensors not due for update
                if i in skippable_steps:
                    step_desc = step.description or f"Step {i+1}: {step.step_type}"
                    logger.info(f"  [Skip] {step_desc} (sensors not due for update)")
                    result.executed_steps += 1  # Count as executed (skipped successfully)
                    result.not_due.extend(step.sensor_ids or [])
                    now = datetime.now().isoformat()
                    execution_log.steps.append(
                        FlowStepLog(
                            step_index=i,
                            step_type=step.step_type,
                            description=step_desc,
                            started_at=now,
                            completed_at=now,
                            success=True,
                            duration_ms=0,
                            details=due_details(step.sensor_ids, skipped=True),
                        )
                    )
                    continue

                # Log step execution
                step_desc = step.description or f"Step {i+1}: {step.step_type}"
                logger.info(f"  Executing: {step_desc}")

                # Create step log
                step_start = time.time()
                step_log = FlowStepLog(
                    step_index=i,
                    step_type=step.step_type,
                    description=step_desc,
                    started_at=datetime.now().isoformat(),
                    success=False,
                )

                # Track sensors captured before this step (to find new ones)
                sensors_before = set(result.captured_sensors.keys())
                not_due_before = len(result.not_due)
                due_before = len(result.due)

                # If a tap leads to a different screen, set expected_activity to help navigation
                if step.step_type == FlowStepType.TAP and not step.expected_activity:
                    next_step = flow.steps[i + 1] if i + 1 < len(flow.steps) else None
                    if next_step and next_step.screen_activity and step.screen_activity:
                        if next_step.screen_activity != step.screen_activity:
                            step.expected_activity = next_step.screen_activity

                # Track activity before step for backtrack counting
                activity_before_step = None
                if flow.backtrack_after and step.step_type == FlowStepType.TAP:
                    try:
                        activity_before_step = (
                            await self.adb_bridge.get_current_activity(flow.device_id)
                        )
                    except Exception as e:
                        logger.debug(f"[FlowExecutor] Could not get activity before step: {e}")

                # Execute step with retry
                try:
                    check = result.reading_check
                    failures_before = check.failures if check else 0
                    success = await self._execute_step_with_retry(
                        flow.device_id, step, result
                    )
                    if check and check.failures > failures_before:
                        success = False  # Also when it ran inside a conditional

                    step_log.success = success

                    # Build step result with details
                    step_result = StepResult(
                        step_index=i,
                        step_type=step.step_type,
                        description=step_desc,
                        success=success,
                        details={},
                    )

                    # Add details based on step type
                    if step.step_type == FlowStepType.CAPTURE_SENSORS:
                        # Find sensors captured in this step
                        sensors_after = set(result.captured_sensors.keys())
                        new_sensors = sensors_after - sensors_before
                        if new_sensors:
                            step_result.details["sensors"] = {
                                sid: {
                                    "value": result.captured_sensors.get(sid),
                                    "name": self._get_sensor_name(flow.device_id, sid),
                                }
                                for sid in new_sensors
                            }

                    elif step.step_type == FlowStepType.EXECUTE_ACTION:
                        # Add action info
                        if hasattr(step, "action_id") and step.action_id:
                            step_result.details["action_id"] = step.action_id
                            step_result.details["action_result"] = (
                                "executed" if success else "failed"
                            )

                    elif step.step_type == FlowStepType.COMPARE_SENSORS and check:
                        step_result.details["comparison"] = check.message

                    result.step_results.append(step_result)

                    if not success:
                        step_log.error = f"Step failed: {step.step_type}"
                        step_result.error_message = f"Step failed: {step.step_type}"
                        if result.failed_step is None:  # Matches error_message
                            result.failed_step = i
                        if not result.error_message:
                            self._set_error_with_hint(
                                result, f"Step {i+1} failed: {step.step_type}"
                            )
                        logger.warning(f"  Step {i+1} failed: {step.step_type}")

                        # After a failed strict tap (#27) the next steps may be
                        # on the wrong screen, so stop there as well.
                        if (
                            flow.stop_on_error
                            or result.stop_flow
                            or strict_tap.contains_strict_tap([step])
                        ):
                            logger.info(
                                f"  Stopping flow (stop_on_error={flow.stop_on_error})"
                            )
                            # Complete step log
                            step_log.completed_at = datetime.now().isoformat()
                            step_log.duration_ms = int(
                                (time.time() - step_start) * 1000
                            )
                            execution_log.steps.append(step_log)
                            break

                    # The next steps would act on the wrong screen, so this stops
                    # the flow without stop_on_error, also from a nested launch.
                    if result.launch_failed:
                        logger.warning("  Stopping flow: app launch failed")
                        step_log.success = step_result.success = False
                        if result.failed_step is None:
                            result.failed_step = i
                        if not result.error_message:
                            self._set_error_with_hint(
                                result, f"Step {i+1} failed: app launch failed"
                            )
                        break

                    result.executed_steps += 1

                    # Track navigation depth for backtrack (count screen-changing taps)
                    if (
                        flow.backtrack_after
                        and step.step_type == FlowStepType.TAP
                        and success
                        and activity_before_step
                    ):
                        try:
                            activity_after_step = (
                                await self.adb_bridge.get_current_activity(
                                    flow.device_id
                                )
                            )
                            if (
                                activity_after_step
                                and activity_after_step != activity_before_step
                            ):
                                # Screen changed - increment navigation depth
                                navigation_depth += 1
                                logger.debug(
                                    f"  [Backtrack] Navigation depth now: {navigation_depth}"
                                )
                        except Exception as e:
                            logger.debug(f"[FlowExecutor] Could not track activity for backtrack: {e}")

                    # Learn Mode: Capture UI elements after screen-changing steps
                    # Learn from BOTH successes AND failures (failures help understand what went wrong)
                    if learn_mode:
                        learn_step_types = {
                            FlowStepType.SCREENSHOT,
                            FlowStepType.LAUNCH_APP,
                            FlowStepType.RESTART_APP,
                            FlowStepType.TAP,
                            FlowStepType.SWIPE,
                            FlowStepType.GO_HOME,
                            FlowStepType.GO_BACK,
                        }
                        if step.step_type in learn_step_types:
                            try:
                                # Get package from step or from flow's first launch_app step
                                step_package = getattr(
                                    step, "package", None
                                ) or getattr(step, "screen_package", None)
                                learned = await self._learn_current_screen(
                                    flow.device_id, step_package
                                )
                                if learned:
                                    # Add step outcome context to learned data
                                    learned['step_success'] = success
                                    learned['step_type'] = step.step_type.value
                                    learned['step_index'] = i
                                    learned['expected_activity'] = getattr(step, 'expected_activity', None)

                                    learned_screens.append(learned)

                                    if success:
                                        logger.info(
                                            f"  [Learn Mode] Captured screen: {learned.get('activity', 'unknown')[:50]}"
                                        )
                                    else:
                                        logger.info(
                                            f"  [Learn Mode] Captured FAILURE context at: {learned.get('activity', 'unknown')[:50]}"
                                        )
                            except Exception as learn_err:
                                logger.warning(
                                    f"  [Learn Mode] Failed to learn screen: {learn_err}"
                                )

                except Exception as step_error:
                    step_log.success = False
                    step_log.error = str(step_error)
                    logger.error(f"  Step {i+1} error: {step_error}")

                    # Add failed step result
                    result.step_results.append(
                        StepResult(
                            step_index=i,
                            step_type=step.step_type,
                            description=step_desc,
                            success=False,
                            error_message=str(step_error),
                        )
                    )

                finally:
                    # Complete step log
                    step_log.details = due_details(
                        result.not_due[not_due_before:],
                        result.due[due_before:],
                    )
                    step_log.completed_at = datetime.now().isoformat()
                    step_log.duration_ms = int((time.time() - step_start) * 1000)
                    execution_log.steps.append(step_log)

            unchecked = await self._reject_unchecked_readings(result)
            if unchecked and result.failed_step is None:
                result.failed_step = next(
                    i
                    for i, step in enumerate(flow.steps)
                    if reading_check.contains_comparison([step])
                )
                result.error_message = result.error_message or (
                    f"Not published, no comparison ran: {', '.join(unchecked)}"
                )

            # A step that failed without stopping the flow counts as executed, but
            # the flow is then only a partial success
            ran_to_end = result.executed_steps == len(flow.steps)
            result.success = ran_to_end and result.failed_step is None
            result.partial_success = ran_to_end and not result.success

            # Update flow metadata
            flow.last_executed = datetime.now(timezone.utc)
            flow.execution_count += 1

            if result.success:
                flow.success_count += 1
                flow.last_success = True
                flow.last_error = None
                logger.info(
                    f"[FlowExecutor] Flow {flow.flow_id} completed successfully"
                )
            else:
                flow.failure_count += 1
                flow.last_success = False
                flow.last_error = result.error_message
                logger.error(
                    f"[FlowExecutor] Flow {flow.flow_id} failed: {result.error_message}"
                )

            if ran_to_end:
                # Backtrack: Navigate back to starting screen for faster next run
                if flow.backtrack_after and navigation_depth > 0:
                    logger.info(
                        f"  [Backtrack] Navigating back {navigation_depth} screen(s) to starting position"
                    )
                    try:
                        for back_step in range(navigation_depth):
                            await self.adb_bridge.keyevent(
                                flow.device_id, "KEYCODE_BACK"
                            )
                            await asyncio.sleep(0.4)  # Brief wait between backs

                        # Verify we're back at starting activity
                        if starting_activity:
                            await asyncio.sleep(0.3)
                            current = await self.adb_bridge.get_current_activity(
                                flow.device_id
                            )
                            if current and self._activity_matches(
                                current, starting_activity
                            ):
                                logger.info(
                                    f"  [Backtrack] Successfully returned to starting screen"
                                )
                            else:
                                logger.debug(
                                    f"  [Backtrack] Ended on {current}, started on {starting_activity}"
                                )
                    except Exception as e:
                        logger.warning(f"  [Backtrack] Failed to navigate back: {e}")
                elif flow.backtrack_after:
                    logger.debug(f"  [Backtrack] No navigation to backtrack (depth=0)")

            # Save updated flow state
            self.flow_manager.save_run_state(flow)

        except Exception as e:
            result.success = False
            self._set_error_with_hint(result, f"Flow execution error: {str(e)}")
            logger.error(
                f"[FlowExecutor] Flow {flow.flow_id} error: {e}", exc_info=True
            )

        finally:
            # Also after an error or when the flow is cancelled
            await self._reject_unchecked_readings(result)
            await self._record_not_reached(flow.device_id, planned_reads, result)

            # Auto-sleep screen ONLY if the flow ran to the end (don't sleep if it stopped - user might be using it!)
            if flow.auto_sleep_after and (result.success or result.partial_success):
                # Check if wizard is active on this device - skip sleep if so
                # NOTE: Device may have multiple IDs (USB serial vs WiFi IP) - check all
                try:
                    from main import wizard_active_devices

                    # Check if any of the wizard active devices match this device
                    wizard_active = False
                    device_id = flow.device_id

                    # Direct match
                    if device_id in wizard_active_devices:
                        wizard_active = True
                    else:
                        # Check alternative IDs - device might be registered by WiFi IP but flow uses USB serial
                        # Get all connected devices and check if any match
                        try:
                            connected = await self.adb_bridge.get_connected_devices()
                            for dev in connected:
                                dev_id = dev.get("id", "")
                                wifi_ip = dev.get("wifi_ip", "")

                                # If this device matches the flow's device
                                if dev_id == device_id or wifi_ip == device_id:
                                    # Check if either ID is in wizard_active
                                    if (
                                        dev_id in wizard_active_devices
                                        or wifi_ip in wizard_active_devices
                                    ):
                                        wizard_active = True
                                        logger.info(
                                            f"  [Headless] Device {device_id} matched wizard active via {dev_id}/{wifi_ip}"
                                        )
                                        break
                        except Exception as e:
                            logger.debug(
                                f"  [Headless] Could not check alternative device IDs: {e}"
                            )

                    if wizard_active:
                        logger.info(
                            f"  [Headless] Skipping auto-sleep - wizard active on device {flow.device_id}"
                        )
                    else:
                        logger.info(
                            f"  [Headless] Auto-sleeping screen after successful flow"
                        )
                        await self.adb_bridge.sleep_screen(flow.device_id)
                except ImportError:
                    # Fallback if import fails (shouldn't happen)
                    logger.info(
                        f"  [Headless] Auto-sleeping screen after successful flow"
                    )
                    await self.adb_bridge.sleep_screen(flow.device_id)
                except Exception as sleep_error:
                    logger.warning(
                        f"  [Headless] Failed to sleep screen: {sleep_error}"
                    )

        result.execution_time_ms = int((time.time() - start_time) * 1000)

        # Complete execution log
        execution_log.completed_at = datetime.now().isoformat()
        execution_log.duration_ms = result.execution_time_ms
        execution_log.success = result.success
        execution_log.error = result.error_message
        execution_log.executed_steps = result.executed_steps

        # Save execution log to history
        try:
            self.execution_history.add_execution(execution_log)
        except Exception as e:
            logger.error(f"[FlowExecutor] Failed to save execution history: {e}")

        logger.info(
            f"[FlowExecutor] Flow {flow.flow_id} finished in {result.execution_time_ms}ms"
        )
        logger.info(f"  Steps executed: {result.executed_steps}/{len(flow.steps)}")
        logger.info(f"  Sensors captured: {len(result.captured_sensors)}")

        # Add learned screens to result if learn_mode was enabled
        if learn_mode and learned_screens:
            result.learned_screens = learned_screens
            logger.info(f"  Screens learned: {len(learned_screens)}")

        # Record execution metrics (if performance monitor enabled)
        if self.performance_monitor:
            try:
                await self.performance_monitor.record_execution(flow, result)
            except Exception as e:
                logger.error(f"[FlowExecutor] Failed to record metrics: {e}")

        return result

    async def execute_consolidated_flows(
        self,
        group: "ConsolidationGroup",
        device_lock: "asyncio.Lock" = None,
    ) -> FlowExecutionResult:
        """
        Execute a consolidated group of flows as a single optimized batch.

        This method executes multiple flows targeting the same app with a single:
        - App launch
        - Unlock cycle
        - Shared navigation prefix

        Args:
            group: ConsolidationGroup containing flows to execute
            device_lock: Optional device lock for ADB operations

        Returns:
            FlowExecutionResult with combined results from all flows
        """
        from .flow_consolidation import ConsolidationGroup

        start_time = time.time()

        # Use first flow for device_id and app info
        if not group.flows:
            return FlowExecutionResult(
                flow_id=group.group_id,
                success=False,
                executed_steps=0,
                error_message="No flows in consolidation group",
                execution_time_ms=0,
            )

        primary_flow = group.flows[0]
        device_id = primary_flow.device_id

        # Create consolidated result
        result = FlowExecutionResult(
            flow_id=group.group_id,
            success=False,
            executed_steps=0,
            captured_sensors={},
            execution_time_ms=0,
        )

        logger.info(
            f"[FlowExecutor] Starting consolidated execution: "
            f"{len(group.flows)} flows, app={group.app_package}, "
            f"savings={group.estimated_savings_seconds:.1f}s"
        )
        all_steps = [step for flow in group.flows for step in flow.steps]
        result.intervals = sensor_due.RunIntervals(group.flows)
        result.age_labels = age_labels.AgeLabels(
            self._needed_age_labels(device_id, all_steps, result.intervals)
        )
        planned_reads = self._plan_reads(device_id, all_steps, result)

        try:
            # Auto-wake screen
            logger.info(f"  [Consolidated] Auto-waking screen")
            wake_success = await self.adb_bridge.ensure_screen_on(
                device_id, timeout_ms=3000
            )
            if not wake_success:
                result.error_message = "Failed to wake screen"
                logger.error(f"  [Consolidated] {result.error_message}")
                result.execution_time_ms = int((time.time() - start_time) * 1000)
                return result

            await asyncio.sleep(0.5)

            # Build consolidated step sequence
            from .flow_consolidation import FlowConsolidator

            consolidator = FlowConsolidator()
            consolidated_steps = consolidator.build_consolidated_steps(group)

            logger.info(
                f"  [Consolidated] Built {len(consolidated_steps)} consolidated steps "
                f"(from {sum(len(f.steps) for f in group.flows)} original steps)"
            )

            # Values from an earlier run must not be reused
            self._session_captured_sensors = {}
            stop_on_error = any(flow.stop_on_error for flow in group.flows)

            for i, step in enumerate(consolidated_steps):
                step_desc = step.description or step.step_type
                logger.debug(f"  [Consolidated] Step {i+1}: {step_desc}")

                error = None
                try:
                    if not await self._execute_single_step(device_id, step, result):
                        error = f"Step {i+1} failed: {step.step_type}"
                except LoopControlSignal as e:
                    error = f"Step {i+1} failed: {e}"

                result.step_results.append(
                    StepResult(
                        step_index=i,
                        step_type=step.step_type,
                        description=step_desc,
                        success=error is None,
                        error_message=error,
                    )
                )

                if error:
                    logger.warning(f"  [Consolidated] {error}")
                    if result.failed_step is None:
                        result.failed_step = i
                        result.error_message = error
                    # Later steps would act on the wrong screen
                    if result.launch_failed or stop_on_error:
                        break
                result.executed_steps += 1

            # Same rules as a single flow
            ran_to_end = result.executed_steps == len(consolidated_steps)
            result.success = ran_to_end and result.failed_step is None
            result.partial_success = ran_to_end and not result.success

            # Update each flow's metadata
            for flow in group.flows:
                flow.last_executed = datetime.now(timezone.utc)
                flow.execution_count += 1
                if result.success:
                    flow.success_count += 1
                    flow.last_success = True
                    flow.last_error = None
                else:
                    flow.failure_count += 1
                    flow.last_success = False
                    flow.last_error = result.error_message
                self.flow_manager.save_run_state(flow)

            logger.info(
                f"[FlowExecutor] Consolidated execution completed: "
                f"{result.executed_steps}/{len(consolidated_steps)} steps, "
                f"{len(result.captured_sensors)} sensors captured"
            )

        except Exception as e:
            result.success = False
            result.error_message = f"Consolidated execution error: {str(e)}"
            logger.error(
                f"[FlowExecutor] Consolidated execution error: {e}", exc_info=True
            )

        finally:
            await self._record_not_reached(device_id, planned_reads, result)

        result.execution_time_ms = int((time.time() - start_time) * 1000)
        return result

    async def _learn_current_screen(
        self, device_id: str, package: str = None
    ) -> Optional[Dict]:
        """
        Learn Mode: Capture UI elements from current screen and update navigation graph.

        Args:
            device_id: Device identifier
            package: Package name (if known)

        Returns:
            Dict with learned screen info, or None if learning failed
        """
        try:
            # Get current activity info
            activity_info = await self.adb_bridge.get_current_activity(
                device_id, as_dict=True
            )
            if not activity_info:
                return None

            current_package = activity_info.get("package", package or "unknown")
            current_activity = activity_info.get("activity", "unknown")

            # Skip system overlays (NotificationShade = Samsung lock screen, StatusBar, etc.)
            skip_activities = {
                "NotificationShade",
                "StatusBar",
                "Keyguard",
                "LockScreen",
                "BiometricPrompt",
            }
            for skip_activity in skip_activities:
                if skip_activity in current_activity:
                    logger.debug(
                        f"  [Learn Mode] Skipping system overlay: {current_activity}"
                    )
                    return None

            # Skip system/launcher screens
            skip_packages = {
                "com.android.launcher",
                "com.samsung.android.launcher",
                "com.google.android.apps.nexuslauncher",
                "com.android.systemui",
                "com.samsung.android.app.cocktailbarservice",
            }
            if current_package in skip_packages:
                logger.debug(
                    f"  [Learn Mode] Skipping system/launcher screen: {current_package}"
                )
                return None

            # If expected package is provided, verify we're on the right app
            if package and current_package != package:
                logger.debug(
                    f"  [Learn Mode] Wrong app - expected {package}, got {current_package}"
                )
                return None

            # Capture UI elements (full mode for learning)
            ui_elements = await self.adb_bridge.get_ui_elements(
                device_id, force_refresh=True, bounds_only=False
            )

            if not ui_elements:
                logger.debug(f"  [Learn Mode] No UI elements captured")
                return None

            # Filter to meaningful elements (with text, resource_id, or clickable)
            meaningful_elements = []
            for el in ui_elements:
                text = el.get("text", "").strip()
                resource_id = el.get("resource_id", "").strip()
                is_clickable = el.get("clickable", False)
                content_desc = el.get("content_desc", "").strip()

                if text or resource_id or is_clickable or content_desc:
                    meaningful_elements.append(
                        {
                            "text": text,
                            "resource_id": resource_id,
                            "bounds": el.get("bounds"),
                            "class": el.get("class", ""),
                            "clickable": is_clickable,
                            "content_desc": content_desc,
                        }
                    )

            # Add screen to navigation graph
            screen = self.navigation_manager.add_screen(
                package=current_package,
                activity=current_activity,
                ui_elements=meaningful_elements,
                display_name=(
                    current_activity.split(".")[-1] if current_activity else None
                ),
                learned_from="learn_mode",
            )

            return {
                "package": current_package,
                "activity": current_activity,
                "screen_id": screen.screen_id if screen else None,
                "element_count": len(meaningful_elements),
                "clickable_count": sum(
                    1 for el in meaningful_elements if el.get("clickable")
                ),
            }

        except Exception as e:
            logger.warning(f"  [Learn Mode] Screen learning failed: {e}")
            return None

    async def _execute_step_with_retry(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Execute step with retry logic

        Args:
            device_id: Device ID
            step: Step to execute
            result: Result object to update

        Returns:
            True if step succeeded, False otherwise
        """
        max_attempts = step.max_retries if step.retry_on_failure else 1
        # A strict tap is sent at most once, also when it is inside a retried
        # conditional or loop (#27)
        strict_taps_before = result.strict_taps_sent
        check = result.reading_check
        failures_before = check.failures if check else 0

        for attempt in range(max_attempts):
            try:
                result.launch_failed = False  # A retry gets a fresh start
                # Phase 8: State validation before step execution
                # Skip validation for certain steps:
                # - launch/restart: app just needs to be open
                # - capture_sensors: just needs UI elements to be present, not exact screen
                skip_validation_steps = {
                    "launch_app",
                    "restart_app",
                    "go_home",
                    "go_back",
                    "capture_sensors",
                    "compare_sensors",  # Does not use the screen itself
                }
                # Normalize step_type for comparison (lowercase, stripped)
                normalized_step_type = (
                    step.step_type.lower().strip() if step.step_type else ""
                )
                step_type_in_skip = normalized_step_type in skip_validation_steps

                # Skip validation for navigation taps/swipes that should transition screens
                is_navigation_transition = (
                    normalized_step_type in {"tap", "swipe"}
                    and step.expected_activity
                    and step.screen_activity
                    and step.expected_activity != step.screen_activity
                )
                if is_navigation_transition:
                    step_type_in_skip = True
                should_validate = step.validate_state and not step_type_in_skip

                # Debug logging to diagnose validation issues
                logger.debug(
                    f"  [StepValidation] step_type='{step.step_type}' normalized='{normalized_step_type}'"
                )
                logger.debug(
                    f"  [StepValidation] step_type in skip_validation_steps: {step_type_in_skip}"
                )
                logger.debug(
                    f"  [StepValidation] validate_state={step.validate_state}, should_validate={should_validate}"
                )

                # Validate if we have ANY validation data (not just screenshot)
                has_validation_data = (
                    step.expected_screenshot
                    or step.expected_ui_elements
                    or step.expected_activity
                    or step.screen_activity  # From recording - can validate we're in same activity
                )
                logger.debug(
                    f"  [StepValidation] has_validation_data={has_validation_data}"
                )
                if should_validate and has_validation_data:
                    logger.debug(f"  Validating state before {step.step_type}")
                    state_valid = await self._validate_state_and_recover(
                        device_id, step, result
                    )
                    if not state_valid:
                        logger.warning(
                            f"  State validation failed for {step.step_type}"
                        )
                        if attempt < max_attempts - 1:
                            logger.info(
                                f"  Retrying step after state recovery (attempt {attempt+2}/{max_attempts})"
                            )
                            await asyncio.sleep(1)
                            continue
                        else:
                            result.error_message = (
                                "State validation failed after recovery attempts"
                            )
                            return False

                # Get handler for this step type
                handler = self.step_handlers.get(step.step_type)
                if not handler:
                    raise ValueError(f"Unknown step type: {step.step_type}")

                # Execute handler
                success = await handler(device_id, step, result)

                if success:
                    return True

                if result.stop_flow or (check and check.failures > failures_before):
                    return False  # A comparison is settled, so don't repeat (#27)
                if result.strict_taps_sent > strict_taps_before:
                    logger.warning("  Not retrying: a strict tap was already sent")
                    return False

                # Retry if more attempts available
                if attempt < max_attempts - 1:
                    logger.info(
                        f"  Retrying step {step.step_type} (attempt {attempt+2}/{max_attempts})"
                    )
                    await asyncio.sleep(1)  # Brief delay before retry

            except Exception as e:
                logger.error(f"  Step execution error: {e}", exc_info=True)
                if (
                    attempt == max_attempts - 1
                    or result.stop_flow
                    or result.strict_taps_sent > strict_taps_before
                ):
                    result.error_message = str(e)
                    return False
                else:
                    logger.info(
                        f"  Retrying after error (attempt {attempt+2}/{max_attempts})"
                    )
                    await asyncio.sleep(1)

        return False

    # ============================================================================
    # Step Handlers
    # ============================================================================

    @staticmethod
    def _spec_resource_id(spec: Dict[str, Any]) -> Optional[str]:
        """Resource id of a saved element. The web UI saves it under either key."""
        return spec.get("resource_id") or spec.get("resource-id")

    async def _extract_timestamp_text(
        self, device_id: str, timestamp_element: Dict[str, Any]
    ) -> Optional[str]:
        """
        Extract text from timestamp element for validation

        Args:
            device_id: Device ID
            timestamp_element: Element config with bounds and resource id

        Returns:
            Current timestamp text or None if not found
        """
        try:
            # Not from the cache, which would never show a change
            elements = await self.adb_bridge.get_ui_elements(
                device_id, force_refresh=True
            )

            # Match by resource id, or by bounds if the element has none
            resource_id = self._spec_resource_id(timestamp_element)
            if resource_id:
                elements = [
                    el for el in elements if el.get("resource_id") == resource_id
                ]

            match = elements[0] if resource_id and elements else None
            target = timestamp_element.get("bounds")
            if target:
                for el in elements:
                    bounds = el.get("bounds")
                    # Small tolerance (10px)
                    if bounds and all(
                        abs(bounds.get(axis, 0) - target.get(axis, 0)) < 10
                        for axis in ("x", "y")
                    ):
                        match = el
                        break

            return (match.get("text") or "").strip() if match else None

        except Exception as e:
            logger.error(f"  Failed to extract timestamp text: {e}")
            return None

    async def _execute_guarded_launch_app(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Launch step that stops the whole flow if it fails (see execute_flow)."""
        success = await self._execute_launch_app(device_id, step, result)
        result.launch_failed = not success
        return success

    async def _execute_launch_app(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Launch app step with smart state validation.

        - Checks if app is already on correct screen (skips launch)
        - If app is open but on wrong screen, force restarts
        - After launch, validates we reached expected activity
        """
        package = step.package
        if not package:
            logger.error("  launch_app step missing package name")
            return False

        # Get expected activity from step or recording context
        expected_activity = step.expected_activity or step.screen_activity

        # Check current state BEFORE launching
        try:
            current = await self.adb_bridge.get_current_activity(device_id)
            current_pkg = (
                current.split("/")[0] if current and "/" in current else current
            )

            logger.debug(f"  Current activity: {current}, Target package: {package}")

            # Already on correct screen (activity match)?
            activity_match = expected_activity and self._activity_matches(
                current, expected_activity
            )
            if activity_match:
                logger.info(f"  App already on correct screen: {expected_activity}")
                return True

            # App is running but not on expected screen - force-stop for clean restart
            # This ensures the app starts fresh instead of resuming from an arbitrary screen
            if current_pkg == package:
                logger.info(
                    f"  App running but not on expected screen, force stopping for clean start..."
                )
                await self.adb_bridge.stop_app(device_id, package)
                await asyncio.sleep(0.5)
            elif current_pkg:
                logger.debug(
                    f"  Different app in foreground: {current_pkg}, will launch {package}"
                )
        except Exception as e:
            logger.debug(f"  Could not check current activity: {e}")

        # Launch app
        logger.debug(f"  Launching app: {package}")
        success = await self.adb_bridge.launch_app(device_id, package)

        if not success:
            logger.warning(f"  Failed to launch app: {package}")
            return False

        # Wait for app to launch
        await asyncio.sleep(2)

        # Validate we reached the target app/screen
        try:
            new_current = await self.adb_bridge.get_current_activity(device_id)
            new_pkg = (
                new_current.split("/")[0]
                if new_current and "/" in new_current
                else new_current
            )

            # Check activity match (if specified)
            if expected_activity:
                if not self._activity_matches(new_current, expected_activity):
                    logger.warning(
                        f"  Launched to {new_current} instead of {expected_activity} - waiting for expected screen"
                    )

                    # Poll for expected activity (up to 8 seconds with 500ms intervals)
                    poll_interval = 0.5
                    max_polls = 16
                    for poll in range(max_polls):
                        await asyncio.sleep(poll_interval)
                        new_current = await self.adb_bridge.get_current_activity(
                            device_id
                        )
                        if self._activity_matches(new_current, expected_activity):
                            logger.info(
                                f"  Expected screen appeared after {(poll + 1) * poll_interval:.1f}s"
                            )
                            return True

                    logger.warning(
                        "  Expected screen still not visible, attempting navigation"
                    )
                    navigation_success = await self._navigate_to_expected_screen(
                        device_id, package, new_current, expected_activity
                    )
                    if navigation_success:
                        logger.info(
                            f"  Reached expected screen after navigation: {expected_activity}"
                        )
                        return True

                    result.error_message = (
                        f"Launch failed: expected '{expected_activity}', but current is '{new_current}'. "
                        "Ensure the app opens to the correct screen or add navigation steps."
                    )
                    logger.error(
                        f"  Could not reach expected screen: {expected_activity}"
                    )
                    return False
                logger.debug(
                    f"  Successfully launched to expected screen: {expected_activity}"
                )
            # At minimum check package match
            elif new_pkg != package:
                logger.warning(
                    f"  Launch may have failed: foreground is {new_pkg} (expected {package})"
                )
            else:
                logger.debug(f"  Successfully launched app: {package}")
        except Exception as e:
            logger.debug(f"  Could not validate target activity: {e}")

        return True

    def _activity_matches(self, current: str, expected: str) -> bool:
        """
        Check if current activity matches expected.
        Supports partial matching (e.g., ".MainActivity" vs "com.app/.MainActivity")
        """
        if not current or not expected:
            return False
        if current == expected:
            return True
        # Try matching just the activity name part (after /)
        current_name = current.split("/")[-1] if "/" in current else current
        expected_name = expected.split("/")[-1] if "/" in expected else expected
        return current_name == expected_name

    async def _execute_wait(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Wait/delay step with optional activity polling or timestamp refresh detection.

        Modes:
        1. If validate_timestamp + timestamp_element: Poll for UI element text change
        2. If screen_activity: Poll for that activity to appear
        3. Otherwise: Simple sleep for duration
        """
        if not step.duration:
            logger.error("  wait step missing duration")
            return False

        duration_seconds = step.duration / 1000.0

        # Mode 1: Timestamp/UI refresh detection
        if step.validate_timestamp and step.timestamp_element:
            logger.info(
                f"  Wait with UI refresh detection (max {step.refresh_max_retries} checks)"
            )

            # Get initial element text
            initial_text = await self._extract_timestamp_text(
                device_id, step.timestamp_element
            )
            if initial_text:
                logger.debug(f"  Initial element text: '{initial_text}'")
            else:
                logger.warning(
                    f"  Could not find timestamp element - falling back to simple wait"
                )
                await asyncio.sleep(duration_seconds)
                return True

            # Poll for text change
            max_retries = step.refresh_max_retries or 3
            retry_delay = (
                step.refresh_retry_delay or 2000
            ) / 1000.0  # Convert to seconds

            for attempt in range(max_retries):
                # Wait before checking (give app time to update)
                await asyncio.sleep(retry_delay)

                # Check if text changed
                new_text = await self._extract_timestamp_text(
                    device_id, step.timestamp_element
                )
                logger.debug(f"  Check {attempt + 1}/{max_retries}: '{new_text}'")

                if new_text and new_text != initial_text:
                    logger.info(
                        f"  UI updated after {attempt + 1} check(s): '{initial_text}' -> '{new_text}'"
                    )
                    return True

                if attempt < max_retries - 1:
                    logger.debug(f"  Text unchanged, waiting for next check...")

            # Max retries reached - continue anyway (soft failure)
            logger.warning(
                f"  UI text unchanged after {max_retries} checks (continuing anyway)"
            )
            return True

        # Mode 2: Activity polling
        expected_activity = step.screen_activity or step.expected_activity
        if expected_activity:
            expected_name = (
                expected_activity.split("/")[-1]
                if "/" in expected_activity
                else expected_activity
            )
            logger.debug(f"  Waiting up to {duration_seconds:.1f}s for {expected_name}")

            poll_interval = 0.5  # Check every 500ms
            max_polls = int(duration_seconds / poll_interval) + 1
            max_polls = min(max_polls, 20)  # Cap at 10 seconds of polling

            for i in range(max_polls):
                try:
                    current = await self.adb_bridge.get_current_activity(device_id)
                    if current and self._activity_matches(current, expected_activity):
                        logger.info(
                            f"  Activity {expected_name} detected after {i * poll_interval:.1f}s"
                        )
                        return True
                except Exception:
                    pass
                await asyncio.sleep(poll_interval)

            # Activity not reached, log warning but don't fail
            logger.warning(
                f"  Activity {expected_name} not detected within {duration_seconds:.1f}s"
            )
            return True  # Continue flow, step may have been for timing only

        # Mode 3: Simple sleep
        logger.debug(f"  Waiting {duration_seconds:.1f}s")
        await asyncio.sleep(duration_seconds)
        return True

    async def _execute_tap(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Tap step with optional navigation verification.

        If step description suggests navigation (contains 'Navigate to'),
        verifies the screen changed after tap.
        """
        if getattr(step, "target_screen_id", None):
            return await self._execute_learned_step(device_id, step, result)
        if getattr(step, "strict", False):
            return await self._execute_strict_tap(device_id, step, result)

        tap_x = step.x
        tap_y = step.y
        element_meta = getattr(step, "element", None)

        if element_meta:
            resource_id = element_meta.get("resource_id") or element_meta.get(
                "resource-id"
            )
            element_text = (
                element_meta.get("text")
                or element_meta.get("content_desc")
                or element_meta.get("content-desc")
            )
            element_class = element_meta.get("class") or element_meta.get("class_name")
            stored_bounds = element_meta.get("bounds")
            element_path = element_meta.get("path") or element_meta.get("element_path")
            parent_path = element_meta.get("parent_path")

            try:
                elements_response = await self.adb_bridge.get_ui_elements(
                    device_id,
                    bounds_only=False,
                    # A cached dump can be a fast one without content_desc
                    force_refresh=bool(
                        element_matcher.get(element_meta, "content_desc_pattern")
                    ),
                )
                ui_elements = (
                    elements_response.get("elements", elements_response)
                    if isinstance(elements_response, dict)
                    else elements_response
                )
                match = self.element_finder.find_element(
                    ui_elements=ui_elements,
                    resource_id=resource_id,
                    element_text=element_text,
                    element_class=element_class,
                    stored_bounds=stored_bounds,
                    element_path=element_path,
                    parent_path=parent_path,
                    content_desc=element_matcher.get(element_meta, "content_desc"),
                    content_desc_pattern=element_matcher.get(
                        element_meta, "content_desc_pattern"
                    ),
                )
                if match.found and match.bounds:
                    tap_x = int(match.bounds["x"] + (match.bounds["width"] / 2))
                    tap_y = int(match.bounds["y"] + (match.bounds["height"] / 2))
                    logger.info(
                        f"  [Tap] Resolved element via {match.method} "
                        f"(confidence={match.confidence:.2f}) -> ({tap_x}, {tap_y})"
                    )
            except Exception as e:
                logger.debug(f"  [Tap] Element resolution skipped: {e}")

        if tap_x is None or tap_y is None:
            logger.error("  tap step missing x/y coordinates")
            return False

        description = step.description or ""
        expected_activity = step.expected_activity
        is_navigation = (
            bool(expected_activity)
            or "navigate" in description.lower()
            or "nav to" in description.lower()
        )

        # Get current activity before tap (for navigation verification)
        activity_before = None
        if is_navigation:
            try:
                activity_before = await self.adb_bridge.get_current_activity(device_id)
            except Exception:
                pass

        # Execute tap
        logger.debug(f"  Tapping at ({tap_x}, {tap_y})")
        await self.adb_bridge.tap(device_id, tap_x, tap_y)

        # For navigation taps, verify screen changed or expected activity appears
        if is_navigation and activity_before:
            await asyncio.sleep(0.8)  # Wait for screen transition

            try:
                activity_after = await self.adb_bridge.get_current_activity(device_id)
                if expected_activity:
                    expected_name = (
                        expected_activity.split("/")[-1]
                        if "/" in expected_activity
                        else expected_activity
                    )
                    if self._activity_matches(activity_after, expected_activity):
                        logger.info(f"  Activity {expected_name} detected after tap")
                        return True
                elif activity_after and activity_after != activity_before:
                    logger.debug(
                        f"  Screen changed: {activity_before.split('/')[-1] if activity_before else '?'} -> "
                        f"{activity_after.split('/')[-1] if activity_after else '?'}"
                    )

                # Screen didn't change or expected activity not reached - retry tap once
                logger.warning("  Screen didn't change after tap, retrying...")
                await asyncio.sleep(0.3)
                await self.adb_bridge.tap(device_id, tap_x, tap_y)
                await asyncio.sleep(0.8)

                if expected_activity:
                    activity_after = await self.adb_bridge.get_current_activity(
                        device_id
                    )
                    if self._activity_matches(activity_after, expected_activity):
                        logger.info(
                            f"  Activity {expected_name} detected after retry tap"
                        )
                        return True

                # Navigation FAILED after retry - handle based on mode
                if expected_activity:
                    final_activity = await self.adb_bridge.get_current_activity(device_id)
                    final_name = final_activity.split('/')[-1] if final_activity and '/' in final_activity else final_activity

                    # Record the navigation failure
                    nav_failure = {
                        "step_description": step.description or f"Tap at ({tap_x}, {tap_y})",
                        "expected_activity": expected_activity,
                        "actual_activity": final_activity,
                        "tap_coordinates": {"x": tap_x, "y": tap_y},
                    }
                    result.navigation_failures.append(nav_failure)

                    if result.strict_mode:
                        logger.error(
                            f"  [Strict Mode] Navigation FAILED: Expected {expected_name}, "
                            f"still on {final_name or 'unknown'}"
                        )
                        return False

                    # Non-strict mode: warn but continue (original behavior)
                    logger.warning(
                        f"  Navigation failed but continuing (strict_mode=False): "
                        f"Expected {expected_name}, on {final_name or 'unknown'}"
                    )

            except Exception as e:
                logger.debug(f"  Could not verify navigation: {e}")

        return True

    async def _execute_learned_step(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Tap or Back between two learned screens, as in a Smart Flow.

        Sent at most once, and only on expected_screen_id. Anything else than
        ending up on target_screen_id ends the flow (see learned_path.py).
        """
        package = step.screen_package
        graph = self.navigation_manager and self.navigation_manager.get_graph(package)
        screens = graph.screens if graph else {}
        source = screens.get(step.expected_screen_id)
        target = screens.get(step.target_screen_id)
        if not source or not target:
            raise strict_tap.StrictTapError(
                "its screens are no longer learned, generate the flow again"
            )

        spec = step.element or {}
        action = TransitionAction(
            action_type=step.step_type,
            element_resource_id=element_matcher.get(spec, "resource_id"),
            element_text=element_matcher.get(spec, "text"),
            element_content_desc=element_matcher.get(spec, "content_desc"),
            element_class=element_matcher.get(spec, "class"),
        )

        def count_input():
            # Counted first: an input that raises may still have reached the device
            result.strict_taps_sent += 1

        try:
            arrived = await learned_path.run_step(
                self.adb_bridge,
                device_id,
                package,
                action,
                source,
                target,
                before_input=count_input,
            )
        except learned_path.ReplayStopped as e:
            raise strict_tap.StrictTapError(str(e)) from e
        if not arrived:
            raise strict_tap.StrictTapError(
                f"{target.display_name or target.activity} did not open"
            )
        return True

    async def _execute_strict_tap(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Tap one uniquely matched element, or nothing (#27, see strict_tap.py).

        The tap is sent at most once. If the expected activity does not open,
        that is reported, but unlike a normal tap it is not repeated.
        """
        tap_x, tap_y = await strict_tap.locate(
            self.adb_bridge, device_id, step.element
        )
        logger.info(f"  [Strict tap] One match, tapping at ({tap_x}, {tap_y})")
        # Counted first: a tap that raises may still have reached the device
        result.strict_taps_sent += 1
        try:
            await self.adb_bridge.tap(device_id, tap_x, tap_y)
        except Exception as e:
            raise strict_tap.StrictTapError(f"tap failed: {e}") from e

        if not step.expected_activity:
            return True
        await asyncio.sleep(0.8)  # Wait for screen transition
        try:
            activity = await self.adb_bridge.get_current_activity(device_id)
        except Exception as e:
            logger.debug(f"  Could not verify navigation: {e}")
            return True
        if self._activity_matches(activity, step.expected_activity):
            return True

        result.navigation_failures.append(
            {
                "step_description": step.description
                or f"Strict tap at ({tap_x}, {tap_y})",
                "expected_activity": step.expected_activity,
                "actual_activity": activity,
                "tap_coordinates": {"x": tap_x, "y": tap_y},
            }
        )
        reason = f"tapped, but {step.expected_activity} did not open"
        if result.strict_mode:
            raise strict_tap.StrictTapError(reason)
        logger.warning(f"  [Strict tap] {reason}, continuing (strict_mode=False)")
        return True

    async def _execute_swipe(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Swipe step"""
        if None in (step.start_x, step.start_y, step.end_x, step.end_y):
            logger.error("  swipe step missing coordinates")
            return False

        duration = step.duration or 300  # Default 300ms
        logger.debug(
            f"  Swiping from ({step.start_x}, {step.start_y}) to ({step.end_x}, {step.end_y})"
        )

        await self.adb_bridge.swipe(
            device_id, step.start_x, step.start_y, step.end_x, step.end_y, duration
        )
        return True

    async def _execute_text(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Text input step"""
        if not step.text:
            logger.error("  text step missing text content")
            return False

        logger.debug(f"  Typing text: {step.text[:50]}...")
        await self.adb_bridge.type_text(device_id, step.text)
        return True

    async def _execute_keyevent(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Keyevent step"""
        if not step.keycode:
            logger.error("  keyevent step missing keycode")
            return False

        logger.debug(f"  Sending keyevent: {step.keycode}")
        await self.adb_bridge.keyevent(device_id, step.keycode)
        return True

    async def _execute_action(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Execute a saved action by ID

        The step should have action_id field specifying which action to execute.
        Uses the action_executor to run the action.
        """
        if not step.action_id:
            logger.error("  execute_action step missing action_id")
            return False

        if not self.action_manager or not self.action_executor:
            logger.error("  execute_action requires action_manager and action_executor")
            return False

        logger.debug(f"  Executing action: {step.action_id}")

        try:
            # Execute the action using action_executor
            # Skip navigation since the flow already navigated to the correct screen
            action_result = await self.action_executor.execute_action_by_id(
                self.action_manager,
                device_id,
                step.action_id,
                skip_navigation=True,  # Flow handles navigation, action executes directly
            )

            # Store result details
            result.details[f"action_{step.action_id}"] = {
                "action_id": step.action_id,
                "success": action_result.success,
                "message": action_result.message,
                "execution_time_ms": action_result.execution_time,
            }

            if action_result.success:
                logger.debug(f"  Action {step.action_id} executed successfully")
                return True
            else:
                logger.error(
                    f"  Action {step.action_id} failed: {action_result.message}"
                )
                return False

        except Exception as e:
            logger.error(f"  Action execution error: {e}")
            result.details[f"action_{step.action_id}"] = {
                "action_id": step.action_id,
                "success": False,
                "error": str(e),
            }
            return False

    async def _execute_pull_refresh(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Pull-to-refresh gesture with optional timestamp validation"""
        logger.debug("  Executing pull-to-refresh")

        # Get device dimensions (use defaults if not available)
        width = 1080
        height = 1920

        # Pull-to-refresh: start near top (15%), drag to middle (55%)
        start_x = width // 2
        start_y = int(height * 0.15)
        end_x = start_x
        end_y = int(height * 0.55)
        duration = 350

        # Check if timestamp validation is enabled
        if step.validate_timestamp and step.timestamp_element:
            logger.debug("  Timestamp validation enabled")

            # Extract initial timestamp before refresh
            initial_timestamp = await self._extract_timestamp_text(
                device_id, step.timestamp_element
            )
            logger.debug(f"  Initial timestamp: {initial_timestamp}")

            # Attempt refresh with retries
            max_retries = step.refresh_max_retries or 3
            retry_delay = (
                step.refresh_retry_delay or 2000
            ) / 1000.0  # Convert to seconds

            for attempt in range(max_retries):
                logger.debug(f"  Refresh attempt {attempt + 1}/{max_retries}")

                # Execute pull-to-refresh gesture
                await self.adb_bridge.swipe(
                    device_id, start_x, start_y, end_x, end_y, duration
                )

                # Wait for refresh to complete
                await asyncio.sleep(retry_delay)

                # Extract new timestamp
                new_timestamp = await self._extract_timestamp_text(
                    device_id, step.timestamp_element
                )
                logger.debug(f"  New timestamp: {new_timestamp}")

                # Check if timestamp changed
                if new_timestamp and new_timestamp != initial_timestamp:
                    logger.info(f"  ✓ Timestamp changed after {attempt + 1} attempt(s)")
                    return True

                # Log retry if timestamp unchanged
                if attempt < max_retries - 1:
                    logger.warning(
                        f"  Timestamp unchanged, retrying refresh ({attempt + 2}/{max_retries})"
                    )

            # Max retries reached
            logger.warning(
                f"  Timestamp still unchanged after {max_retries} attempts (soft failure)"
            )
            return True  # Continue flow anyway (soft failure)

        else:
            # No timestamp validation - execute once
            await self.adb_bridge.swipe(
                device_id, start_x, start_y, end_x, end_y, duration
            )

            # Wait a moment for refresh to complete
            await asyncio.sleep(0.8)
            return True

    async def _execute_restart_app(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Restart app - force stop and relaunch using batch commands for speed
        With optional timestamp validation to ensure data actually updated

        Uses PersistentADBShell for 50-70% faster execution vs. individual commands
        """
        if not step.package:
            logger.error("  restart_app step missing package name")
            return False

        logger.debug(f"  Restarting app: {step.package} (batch mode)")

        # Check if timestamp validation is enabled
        if step.validate_timestamp and step.timestamp_element:
            logger.debug("  Timestamp validation enabled")

            # Extract initial timestamp before restart
            initial_timestamp = await self._extract_timestamp_text(
                device_id, step.timestamp_element
            )
            logger.debug(f"  Initial timestamp: {initial_timestamp}")

            # Attempt restart with retries
            max_retries = step.refresh_max_retries or 3
            retry_delay = (
                step.refresh_retry_delay or 2000
            ) / 1000.0  # Convert to seconds

            for attempt in range(max_retries):
                logger.debug(f"  Restart attempt {attempt + 1}/{max_retries}")

                try:
                    # Execute stop and launch in a single batch (50-70% faster)
                    commands = [
                        f"am force-stop {step.package}",  # Force stop the app
                        "sleep 0.5",  # Wait for stop to complete
                        f"monkey -p {step.package} -c android.intent.category.LAUNCHER 1",  # Relaunch
                    ]

                    results = await self.adb_bridge.execute_batch_commands(
                        device_id, commands
                    )

                    # Check if all commands succeeded
                    all_success = all(success for success, _ in results)

                    if not all_success:
                        # Log which command failed
                        for i, (success, output) in enumerate(results):
                            if not success:
                                logger.error(f"  Batch command {i} failed: {output}")
                        return False

                    # Wait for app to fully start
                    await asyncio.sleep(1.5)

                except Exception as e:
                    logger.error(
                        f"  Batch restart failed, falling back to sequential: {e}"
                    )

                    # Fallback to sequential execution
                    await self.adb_bridge.stop_app(device_id, step.package)
                    await asyncio.sleep(0.5)
                    success = await self.adb_bridge.launch_app(device_id, step.package)
                    if not success:
                        return False
                    await asyncio.sleep(1.5)

                # Wait for refresh to complete
                await asyncio.sleep(retry_delay)

                # Extract new timestamp
                new_timestamp = await self._extract_timestamp_text(
                    device_id, step.timestamp_element
                )
                logger.debug(f"  New timestamp: {new_timestamp}")

                # Check if timestamp changed
                if new_timestamp and new_timestamp != initial_timestamp:
                    logger.info(f"  ✓ Timestamp changed after {attempt + 1} attempt(s)")
                    return True

                # Log retry if timestamp unchanged
                if attempt < max_retries - 1:
                    logger.warning(
                        f"  Timestamp unchanged, retrying restart ({attempt + 2}/{max_retries})"
                    )

            # Max retries reached
            logger.warning(
                f"  Timestamp still unchanged after {max_retries} attempts (soft failure)"
            )
            return True  # Continue flow anyway (soft failure)

        else:
            # No timestamp validation - execute once
            try:
                # Execute stop and launch in a single batch (50-70% faster)
                commands = [
                    f"am force-stop {step.package}",  # Force stop the app
                    "sleep 0.5",  # Wait for stop to complete
                    f"monkey -p {step.package} -c android.intent.category.LAUNCHER 1",  # Relaunch
                ]

                results = await self.adb_bridge.execute_batch_commands(
                    device_id, commands
                )

                # Check if all commands succeeded
                all_success = all(success for success, _ in results)

                if not all_success:
                    # Log which command failed
                    for i, (success, output) in enumerate(results):
                        if not success:
                            logger.error(f"  Batch command {i} failed: {output}")
                    return False

                # Wait for app to fully start
                await asyncio.sleep(1.5)

                logger.debug(f"  App restart complete: {step.package}")
                return True

            except Exception as e:
                logger.error(f"  Batch restart failed, falling back to sequential: {e}")

                # Fallback to sequential execution
                await self.adb_bridge.stop_app(device_id, step.package)
                await asyncio.sleep(0.5)
                success = await self.adb_bridge.launch_app(device_id, step.package)
                await asyncio.sleep(1.5)

                return success

    async def _execute_capture_sensors(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Capture sensors at this step with smart element detection

        Process:
        1. Capture screenshot
        2. Get UI elements (full info for smart detection)
        3. For each sensor, use smart element finder to locate dynamically
        4. Extract value using found bounds
        5. Publish to MQTT immediately
        6. Store in result
        """
        if not step.sensor_ids:
            logger.warning("  capture_sensors step has no sensor_ids")
            return True

        # Check which sensors actually need updating based on their individual intervals
        sensors_to_capture = []
        sensors_skipped = []
        if getattr(result, "age_labels", None) is None:  # Not part of a flow run
            result.age_labels = age_labels.AgeLabels()

        for sensor_id in step.sensor_ids:
            sensor = self.sensor_manager.get_sensor(device_id, sensor_id)
            if not sensor:
                # Try stable ID lookup
                sensor = self._find_sensor_by_stable_id(device_id, sensor_id)

            needs_update, seconds_until = self._sensor_needs_update(
                sensor, device_id, sensor_id, getattr(result, "intervals", None)
            )
            check = getattr(result, "reading_check", None)
            if check and check.involves(sensor_id):
                needs_update = True
            if sensor_id in result.age_labels.needed:
                needs_update = True

            if needs_update or result.force_execute:
                sensors_to_capture.append(sensor_id)
            else:
                sensors_skipped.append((sensor_id, sensor.friendly_name if sensor else sensor_id, seconds_until))

        result.due.extend(sensors_to_capture)

        # Log skipped sensors
        if sensors_skipped:
            result.not_due.extend(sensor_id for sensor_id, _, _ in sensors_skipped)
            skipped_names = [f"{name} ({int(secs)}s remaining)" for _, name, secs in sensors_skipped]
            logger.info(f"  [Interval] Skipping {len(sensors_skipped)} sensors (not due yet): {', '.join(skipped_names)}")

        # If ALL sensors can be skipped, return early (saves screenshot + UI dump time)
        if not sensors_to_capture:
            logger.info(f"  [Interval] All {len(step.sensor_ids)} sensors skipped - none due for update")
            return True  # Success - nothing to capture, but not a failure

        logger.debug(f"  Capturing {len(sensors_to_capture)}/{len(step.sensor_ids)} sensors (interval-based filtering)")

        # Freshness (#26): ids already handled, so a late error can't relabel them
        freshness_done = set()

        try:
            # 0a. Quick check for NotificationShade/StatusBar - dismiss immediately if present
            current_activity = await self.adb_bridge.get_current_activity(device_id)
            if current_activity and (
                "NotificationShade" in current_activity
                or "StatusBar" in current_activity
            ):
                logger.info(
                    f"  [SensorCapture] NotificationShade detected, dismissing..."
                )
                # Use the fastest dismissal method first
                conn = self.adb_bridge.devices.get(device_id)
                if conn:
                    await conn.shell("cmd statusbar collapse")
                    await asyncio.sleep(0.3)
                    # If still showing, try HOME key
                    current_activity = await self.adb_bridge.get_current_activity(
                        device_id
                    )
                    if current_activity and "NotificationShade" in current_activity:
                        await conn.shell("input keyevent 3")  # HOME
                        await asyncio.sleep(0.3)
                logger.info(f"  [SensorCapture] NotificationShade dismissed")

            # 0b. Validate correct app AND screen is visible before capturing
            expected_package = step.screen_package
            expected_activity = step.screen_activity  # Activity when sensor was created

            if not expected_package and step.sensor_ids:
                # Try to get expected package from first sensor's source
                first_sensor = self.sensor_manager.get_sensor(
                    device_id, step.sensor_ids[0]
                )
                if (
                    first_sensor
                    and first_sensor.source
                    and first_sensor.source.element_resource_id
                ):
                    # Extract package from resource ID (e.g., "com.byd.bydautolink:id/tem_tv" -> "com.byd.bydautolink")
                    resource_id = first_sensor.source.element_resource_id
                    if ":id/" in resource_id:
                        expected_package = resource_id.split(":id/")[0]

            current_activity = await self.adb_bridge.get_current_activity(device_id)
            current_package = (
                current_activity.split("/")[0]
                if current_activity and "/" in current_activity
                else current_activity
            )
            current_activity_name = (
                current_activity.split("/")[-1]
                if current_activity and "/" in current_activity
                else current_activity
            )

            # Check if on correct ACTIVITY (specific screen within app)
            if expected_activity:
                expected_activity_name = (
                    expected_activity.split("/")[-1]
                    if "/" in expected_activity
                    else expected_activity
                )
                activity_match = self._activity_matches(
                    current_activity, expected_activity
                )

                if not activity_match:
                    # Screen mismatch - poll for expected activity (app may still be loading)
                    logger.warning(
                        f"Screen mismatch during sensor capture. "
                        f"Expected activity: '{expected_activity_name}', "
                        f"but the current activity is: '{current_activity_name}'. "
                        f"Full expected: '{expected_activity}', "
                        f"Full current: '{current_activity}'."
                    )
                    logger.info(
                        f"  Waiting for '{expected_activity_name}' to appear..."
                    )

                    # Poll for expected activity (up to 8 seconds with 500ms intervals)
                    poll_interval = 0.5
                    max_polls = 16  # 8 seconds total
                    activity_found = False

                    for poll in range(max_polls):
                        await asyncio.sleep(poll_interval)
                        current_activity = await self.adb_bridge.get_current_activity(
                            device_id
                        )
                        if self._activity_matches(current_activity, expected_activity):
                            logger.info(
                                f"  Activity {expected_activity_name} appeared after {(poll + 1) * poll_interval:.1f}s"
                            )
                            activity_found = True
                            break
                        # Log progress every 2 seconds
                        if (poll + 1) % 4 == 0:
                            curr_name = (
                                current_activity.split("/")[-1]
                                if current_activity and "/" in current_activity
                                else current_activity
                            )
                            logger.debug(
                                f"  Still waiting... Current: {curr_name} ({(poll + 1) * poll_interval:.1f}s)"
                            )

                    if not activity_found:
                        # Final attempt: check if it's NotificationShade blocking us
                        current_activity = await self.adb_bridge.get_current_activity(
                            device_id
                        )
                        current_package = (
                            current_activity.split("/")[0]
                            if current_activity and "/" in current_activity
                            else current_activity
                        )

                        # First, dismiss NotificationShade if that's what's blocking
                        if current_activity and "NotificationShade" in current_activity:
                            logger.info(
                                f"  NotificationShade blocking recovery, dismissing..."
                            )
                            conn = self.adb_bridge.devices.get(device_id)
                            if conn:
                                await conn.shell("cmd statusbar collapse")
                                await asyncio.sleep(0.3)
                                await conn.shell("input keyevent 3")  # HOME as backup
                                await asyncio.sleep(0.5)
                            current_activity = (
                                await self.adb_bridge.get_current_activity(device_id)
                            )
                            current_package = (
                                current_activity.split("/")[0]
                                if current_activity and "/" in current_activity
                                else current_activity
                            )
                            if self._activity_matches(
                                current_activity, expected_activity
                            ):
                                logger.info(
                                    f"  NotificationShade dismissed, now on correct screen"
                                )
                                activity_found = True

                        if (
                            not activity_found
                            and expected_package
                            and current_package != expected_package
                        ):
                            if result.reading_again:
                                raise RuntimeError("the app is not open")
                            logger.info(
                                f"  Attempting recovery: launching {expected_package}"
                            )
                            success = await self.adb_bridge.launch_app(
                                device_id, expected_package
                            )
                            if success:
                                await asyncio.sleep(2)  # Reduced from 3s to 2s
                                new_activity = (
                                    await self.adb_bridge.get_current_activity(
                                        device_id
                                    )
                                )
                                if self._activity_matches(
                                    new_activity, expected_activity
                                ):
                                    logger.info(
                                        f"  Recovery successful: reached {expected_activity_name}"
                                    )
                                    activity_found = True

                        if not activity_found:
                            current_activity_name = (
                                current_activity.split("/")[-1]
                                if current_activity and "/" in current_activity
                                else current_activity
                            )
                            logger.error(
                                f"Timeout waiting for expected screen '{expected_activity_name}'. "
                                f"The current screen is still '{current_activity_name}'. "
                                f"Sensors may not be found. Please check the flow sequence. "
                                f"Hint: Ensure navigation steps (taps, swipes) correctly lead to this screen, "
                                f"or add a longer WAIT step."
                            )
                else:
                    logger.debug(f"  Correct screen: {current_activity_name}")

            # Check if on correct PACKAGE (app) - fallback if no activity specified
            elif expected_package:
                if current_package != expected_package:
                    logger.warning(
                        f"  Wrong app in foreground: {current_package} (expected: {expected_package})"
                    )
                    if result.reading_again:
                        raise RuntimeError("the app is not open")

                    # Try to recover by launching the expected app
                    logger.info(
                        f"  Attempting recovery: launching {expected_package}..."
                    )

                    # Force stop and relaunch to get clean state
                    try:
                        await self.adb_bridge.stop_app(device_id, expected_package)
                        await asyncio.sleep(0.5)
                    except Exception as e:
                        logger.debug(f"  Could not force-stop: {e}")

                    # Launch the app
                    success = await self.adb_bridge.launch_app(
                        device_id, expected_package
                    )
                    if success:
                        await asyncio.sleep(2)  # Wait for app to load
                        logger.info(f"  Recovery: Launched {expected_package}")

                        # Verify we're now on the correct app
                        new_activity = await self.adb_bridge.get_current_activity(
                            device_id
                        )
                        new_package = (
                            new_activity.split("/")[0]
                            if new_activity and "/" in new_activity
                            else new_activity
                        )
                        if new_package == expected_package:
                            logger.info(
                                f"  Recovery successful: now on {expected_package}"
                            )
                        else:
                            logger.warning(
                                f"  Recovery may have failed: still on {new_package}"
                            )
                    else:
                        logger.warning(
                            f"  Recovery failed: could not launch {expected_package}"
                        )
                else:
                    logger.debug(f"  Correct app in foreground: {current_package}")

            # 1. Capture screenshot
            screenshot_bytes = await self.adb_bridge.capture_screenshot(device_id)
            if not screenshot_bytes:
                logger.error("  Failed to capture screenshot")
                await self._record_capture_failures(
                    device_id, sensors_to_capture, "screenshot_failed", result
                )
                return False

            # Convert to PIL Image for text extraction
            screenshot_image = Image.open(io.BytesIO(screenshot_bytes))

            # 2. Get UI elements with FULL info for smart element detection
            # (not bounds_only - we need resource_id, text, class for smart matching)
            # An age label (#26) counts from the moment of the dump, so for those
            # sensors a dump cached by an earlier step will not do.
            # For a linked sensor the value must not be older than the label.
            has_age_label = any(
                source_time.uses_label(sensor) or age_labels.uses_link(sensor)
                for sensor in (
                    self.sensor_manager.get_sensor(device_id, sid)
                    or self._find_sensor_by_stable_id(device_id, sid)
                    for sid in sensors_to_capture
                )
            )
            # A cached dump can also be a fast one without content_desc (#27)
            needs_descriptions = any(
                element_matcher.sensor_uses_content_desc(
                    self.sensor_manager.get_sensor(device_id, sid)
                    or self._find_sensor_by_stable_id(device_id, sid)
                )
                for sid in sensors_to_capture
            )
            # A comparison needs what is on the screen now (#27)
            check = getattr(result, "reading_check", None)
            is_compared = bool(check) and any(map(check.involves, sensors_to_capture))
            snapshot_time = freshness.utcnow()
            ui_elements = await self.adb_bridge.get_ui_elements(
                device_id,
                force_refresh=has_age_label or needs_descriptions or is_compared,
                bounds_only=False,
            )

            # 3. Extract each sensor and collect for batch publishing
            # Only process sensors that need updating (filtered by interval above)
            sensor_updates = []  # List of (sensor, value) tuples for batch publishing
            failed_reads = []  # (sensor, reason) for freshness tracking (#26)
            cached_count = 0
            empty_count = 0  # Element found but extraction yielded nothing usable
            interval_skipped_count = len(step.sensor_ids) - len(sensors_to_capture)
            for sensor_id in sensors_to_capture:
                # Check session cache first - avoid redundant captures
                if sensor_id in self._session_captured_sensors:
                    cached_value = self._session_captured_sensors[sensor_id]
                    result.captured_sensors[sensor_id] = cached_value
                    cached_count += 1
                    freshness_done.add(sensor_id)  # not a new read
                    logger.debug(
                        f"  Sensor {sensor_id}: using cached value '{cached_value}'"
                    )
                    continue

                sensor = self.sensor_manager.get_sensor(device_id, sensor_id)
                if not sensor:
                    # Try to find sensor by stable_device_id (may be on different port)
                    sensor = self._find_sensor_by_stable_id(device_id, sensor_id)
                    if not sensor:
                        logger.warning(f"  Sensor {sensor_id} not found, skipping")
                        continue

                try:
                    # Smart element detection - find element dynamically
                    stored_bounds = None
                    if sensor.source.custom_bounds:
                        stored_bounds = {
                            "x": sensor.source.custom_bounds.x,
                            "y": sensor.source.custom_bounds.y,
                            "width": sensor.source.custom_bounds.width,
                            "height": sensor.source.custom_bounds.height,
                        }

                    anchored = getattr(sensor.source, "anchored", None)
                    desc_spec = element_matcher.source_spec(sensor.source)
                    if anchored:
                        # #27: anchor is rechecked in this same snapshot, and a
                        # miss or an ambiguous match fails only this sensor.
                        match = self._anchored_match(ui_elements, anchored)
                    elif desc_spec:
                        # Same rule: one match or a failed read
                        match = self._content_desc_match(ui_elements, desc_spec)
                    else:
                        match = self.element_finder.find_element(
                            ui_elements=ui_elements,
                            resource_id=sensor.source.element_resource_id,
                            element_text=sensor.source.element_text,
                            element_class=sensor.source.element_class,
                            stored_bounds=stored_bounds,
                        )

                    if not match.found:
                        logger.warning(
                            f"  Could not locate element for {sensor.friendly_name}: {match.message}"
                        )
                        failed_reads.append((sensor, freshness.REASON_NOT_FOUND))
                        continue

                    # Log detection method for debugging
                    if match.method != "stored_bounds":
                        logger.info(
                            f"  Smart detection for {sensor.friendly_name}: {match.method} (confidence: {match.confidence:.0%})"
                        )

                    # Use found bounds for extraction
                    extraction_bounds = match.bounds

                    # Extract value from element's text using extraction rule
                    raw_text = match.element.get("text", "") if match.element else ""
                    if (anchored or desc_spec) and match.element and not raw_text:
                        raw_text = anchored_selector.element_text(match.element)
                    used_fallback = False
                    if raw_text:
                        value, used_fallback = self.text_extractor.extract_outcome(
                            raw_text, sensor.extraction_rule
                        )
                    else:
                        logger.warning(
                            f"  Element has no text for {sensor.friendly_name}"
                        )
                        value = (
                            sensor.extraction_rule.fallback_value
                            if sensor.extraction_rule
                            else None
                        )
                        used_fallback = value is not None

                    # Empty/missing extraction is a failed capture, not a value.
                    # Keep last good current_value + last_updated, don't cache,
                    # don't publish. "0" / 0 and a non-empty fallback_value
                    # are real values and still pass.
                    if value is None or (
                        isinstance(value, str) and not value.strip()
                    ):
                        logger.warning(
                            f"  Empty extraction for {sensor.friendly_name} "
                            f"(raw text {raw_text!r}), keeping last value"
                        )
                        empty_count += 1
                        failed_reads.append((sensor, freshness.REASON_EMPTY))
                        continue

                    # Tracked sensors (#26): a fallback is a failed read. Keep
                    # the last good value; publishing it would look like data.
                    if used_fallback and freshness.is_tracked(sensor):
                        logger.warning(
                            f"  Only the fallback was available for "
                            f"{sensor.friendly_name}, keeping last value"
                        )
                        empty_count += 1
                        failed_reads.append((sensor, freshness.REASON_FALLBACK))
                        continue

                    # Store in result and session cache
                    result.captured_sensors[sensor_id] = value
                    self._session_captured_sensors[sensor_id] = value  # Cache for dedup
                    if check and not used_fallback:
                        check.note(sensor_id, value)

                    logger.debug(f"  Captured {sensor.friendly_name}: {value}")

                    # Collect for batch publishing (20-30% faster than individual)
                    sensor_updates.append((sensor, value))

                    # Check if element moved significantly from stored position
                    if (
                        match.method
                        not in ("stored_bounds", "anchored", "content_desc_unique")
                        and stored_bounds
                        and match.bounds
                    ):
                        is_similar, distance = self.element_finder.compare_bounds(
                            stored_bounds, match.bounds
                        )
                        if not is_similar and distance > 10:  # Moved more than 10px
                            if result.repair_mode:
                                # Auto-repair: Update sensor bounds
                                logger.info(
                                    f"  [Repair Mode] Element moved {distance:.0f}px - auto-updating bounds"
                                )
                                try:
                                    # Update the sensor's element bounds
                                    old_bounds = sensor.element_bounds.copy() if sensor.element_bounds else None
                                    sensor.element_bounds = match.bounds
                                    self.sensor_manager.update_sensor(sensor)

                                    # Track the repair in result
                                    result.bounds_repaired.append({
                                        "sensor_id": sensor_id,
                                        "sensor_name": sensor.friendly_name,
                                        "old_bounds": old_bounds,
                                        "new_bounds": match.bounds,
                                        "drift_distance": distance,
                                        "detection_method": match.method,
                                    })
                                    logger.info(
                                        f"  [Repair Mode] Updated bounds for {sensor.friendly_name}"
                                    )
                                except Exception as repair_err:
                                    logger.warning(
                                        f"  [Repair Mode] Failed to update bounds: {repair_err}"
                                    )
                            else:
                                logger.info(
                                    f"  Element moved {distance:.0f}px - consider updating sensor bounds (use repair_mode=true to auto-fix)"
                                )

                except Exception as e:
                    logger.error(f"  Failed to extract sensor {sensor_id}: {e}")
                    failed_reads.append(
                        (sensor, f"{freshness.REASON_EXTRACTION_ERROR}: {e}")
                    )
                    # Continue with other sensors (don't fail entire step)

            # Freshness (#26): one clock for this capture. Record before publishing
            # so the state's attributes carry it. No-op for sensors not opted in.
            capture_time = freshness.utcnow()
            readings = [
                reading_check.Reading(
                    sensor, value, capture_time, ui_elements, snapshot_time
                )
                for sensor, value in sensor_updates
            ]
            freshness_done.update(sensor.sensor_id for sensor, _ in sensor_updates)
            result.tried_sensors.update(freshness_done)
            if check:
                readings, rejected = check.split(readings)
                for reading, reason in rejected:
                    await self._reject_readings([reading], reason, result)
            for sensor, reason in failed_reads:
                freshness_done.add(sensor.sensor_id)
                result.tried_sensors.add(sensor.sensor_id)
                result.age_labels.forget(sensor.sensor_id)
                if check:
                    check.note_failure(sensor.sensor_id)
                if freshness.record_failure(sensor, reason, now=capture_time):
                    await self._persist_failed_read(sensor)

            await self._publish_readings(readings, result)

            # Log capture results
            fresh_count = len(sensor_updates)
            total_sensors = len(step.sensor_ids)
            if fresh_count > 0:
                logger.info(f"  Sensors captured: {fresh_count}")
            if cached_count > 0:
                logger.info(
                    f"  Session cache: {cached_count}/{total_sensors} from cache, {fresh_count} freshly captured"
                )
            if interval_skipped_count > 0:
                logger.debug(
                    f"  Interval skip: {interval_skipped_count}/{total_sensors} skipped (not due for update)"
                )
            if empty_count > 0:
                logger.warning(
                    f"  Empty extraction: {empty_count}/{total_sensors} sensors "
                    f"not updated (kept last value)"
                )
            # Only fail if no sensors were captured AND none were skipped by interval
            # (interval-skipped sensors are intentional, not failures)
            if fresh_count == 0 and cached_count == 0 and interval_skipped_count == 0:
                logger.warning(f"  No sensors captured (0/{total_sensors})")
                return False

            return True

        except Exception as e:
            logger.error(f"  Sensor capture failed: {e}", exc_info=True)
            await self._record_capture_failures(
                device_id,
                [sid for sid in sensors_to_capture if sid not in freshness_done],
                f"{freshness.REASON_CAPTURE_ERROR}: {e}",
                result,
            )
            return False

    async def _publish_readings(self, readings, result) -> None:
        """Record, publish and save what was read (freshness goes out with it)."""
        for r in readings:
            freshness.record_success(r.sensor, now=r.capture_time, value=r.value)
            source_time.record_from_label(r.sensor, r.ui_elements, r.snapshot_time)
            result.age_labels.note(r.sensor, r.ui_elements, r.snapshot_time)
        for r in readings:  # After all labels, whatever the order of the sensors
            result.age_labels.record(r.sensor, r.ui_elements, r.snapshot_time)

        # Ensure MQTT discovery is published before state (auto-recreates deleted entities)
        for r in readings:
            try:
                await self.mqtt_manager.publish_discovery(r.sensor)
            except Exception as e:
                logger.debug(f"  Discovery publish for {r.sensor.sensor_id}: {e}")

        # Batch publish all sensor states at once (20-30% faster)
        if readings:
            batch_result = await self.mqtt_manager.publish_state_batch(
                [(r.sensor, r.value) for r in readings]
            )
            logger.debug(
                f"  Batch published {batch_result['success']}/{len(readings)} sensors to MQTT"
            )

        # Persist captured sensor values to disk (fixes stale current_value issue)
        error = None
        for r in readings:
            r.sensor.current_value = str(r.value) if r.value is not None else None
            r.sensor.last_updated = r.capture_time
            if getattr(result, "intervals", None):
                result.intervals.note_reading(r.sensor)
            try:
                self.sensor_manager.update_sensor(r.sensor)
                logger.debug(f"  Persisted {r.sensor.friendly_name} = {r.value}")
            except Exception as e:  # E.g. deleted meanwhile. Save the others first
                error = error or e
        if error:
            raise error

    async def _reject_readings(self, readings, reason: str, result) -> None:
        """Readings that must not be published count as failed reads (#27)."""
        now = freshness.utcnow()
        for r in readings:
            logger.warning(f"  Not publishing {r.sensor.friendly_name}: {reason}")
            self._forget_reading(r.sensor.sensor_id, result)
        for r in self._with_current_sensors(readings):
            if freshness.record_failure(r.sensor, reason, now=now):
                await self._persist_failed_read(r.sensor)

    def _forget_reading(self, sensor_id: str, result) -> None:
        """A value that was not published must not show up in the results."""
        result.captured_sensors.pop(sensor_id, None)
        self._session_captured_sensors.pop(sensor_id, None)
        for step_result in result.step_results:
            step_result.details.get("sensors", {}).pop(sensor_id, None)

    def _with_current_sensors(self, readings) -> list:
        """The sensors may have been edited or deleted while they were held back."""
        current = []
        for r in readings:
            sensor = self.sensor_manager.get_sensor(
                r.sensor.device_id, r.sensor.sensor_id
            )
            if sensor:
                current.append(dataclasses.replace(r, sensor=sensor))
        return current

    async def _reject_unchecked_readings(self, result) -> List[str]:
        """At the end of a flow: readings whose comparison was never reached."""
        if not result.reading_check:
            return []
        readings = result.reading_check.take_unchecked()
        await self._reject_readings(
            readings, reading_check.REASON_NOT_COMPARED, result
        )
        return [r.sensor.sensor_id for r in readings]

    async def _execute_compare_sensors(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Publish the dependent readings only if the others agree (#27).

        See utils/reading_check.py. Fails if they do not, but the flow goes on,
        unless the way back for a second reading failed: then the phone may be on
        any screen.
        """
        check = result.reading_check
        if check is None:  # Run on its own, so nothing was read
            check = result.reading_check = reading_check.ReadingCheck([step])
        if check.is_decided(step):  # In a loop: once per run
            return check.agreed(step)

        reason, message = check.compare(step)
        dropped = []
        try:
            if reason == reading_check.REASON_DISAGREE and step.reread_steps:
                logger.info(f"  {message}, reading them once more")
                dropped = check.start_reread(step)
                result.reading_again = True
                await self._read_again(device_id, step, result)
                reason, message = check.compare(step)
        finally:
            result.reading_again = False
            # Also if reading again failed: nothing may stay held back
            held = check.decide(step, reason, message)
            again = {r.sensor.sensor_id for r in held}
            if reason:
                await self._reject_readings(held, reason, result)
            # Read next to values that did not agree, and not read again since
            for r in dropped:
                sensor_id = r.sensor.sensor_id
                if check.is_missed(sensor_id):  # Already counted as failed
                    self._forget_reading(sensor_id, result)
                elif sensor_id not in again:
                    await self._reject_readings(
                        [r], reason or reading_check.REASON_DISAGREE, result
                    )
        logger.info(f"  {message}")
        if reason:
            result.error_message = result.error_message or message
            return False
        await self._publish_readings(self._with_current_sensors(held), result)
        return True

    async def _read_again(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> None:
        last = step.reread_steps[-1]
        for nested in step.reread_steps:
            for sensor_id in nested.sensor_ids or []:
                self._session_captured_sensors.pop(sensor_id, None)
            try:
                success = await self._execute_single_step(device_id, nested, result)
            except strict_tap.StrictTapError:
                result.stop_flow = True
                raise
            if nested.step_type == FlowStepType.CAPTURE_SENSORS:
                # Judged by the comparison. Without a value there is no need to go
                # on, but the next steps of the flow expect the last screen.
                if nested is not last and any(
                    map(result.reading_check.is_missed, step.compare_sensor_ids)
                ):
                    result.stop_flow = True
                    return
            elif not success:
                result.stop_flow = True
                raise strict_tap.StrictTapError(
                    f"could not go back to read again ({nested.step_type} failed)"
                )

    async def _persist_failed_read(self, sensor) -> None:
        """Save and publish freshness after a failed read (#26). State is not
        published, so the last good value stays as it is."""
        try:
            self.sensor_manager.update_sensor(sensor)
        except Exception as e:
            logger.warning(f"  Could not save failed read for {sensor.sensor_id}: {e}")
        try:
            await self.mqtt_manager.publish_attributes(
                sensor, sensor_attributes(sensor)
            )
        except Exception as e:
            logger.debug(f"  Attribute publish for {sensor.sensor_id}: {e}")

    def _plan_reads(self, device_id: str, steps, result) -> Dict[str, Any]:
        """Tracked sensors this run should read, with their last attempt (#26)."""
        planned = {}
        for step in steps:
            if step.step_type != FlowStepType.CAPTURE_SENSORS:
                continue
            for sensor_id in step.sensor_ids or []:
                try:
                    sensor = self.sensor_manager.get_sensor(
                        device_id, sensor_id
                    ) or self._find_sensor_by_stable_id(device_id, sensor_id)
                    # Same rule as in _execute_capture_sensors
                    if freshness.is_tracked(sensor) and (
                        result.force_execute
                        or self._sensor_needs_update(
                            sensor, device_id, sensor_id, result.intervals
                        )[0]
                        or (
                            result.reading_check
                            and result.reading_check.involves(sensor_id)
                        )
                        or (result.age_labels and sensor_id in result.age_labels.needed)
                    ):
                        planned[sensor_id] = freshness.last_attempt(sensor)
                except Exception as e:  # The capture step reports it
                    logger.debug(f"  Could not look up sensor {sensor_id}: {e}")
        return planned

    async def _record_not_reached(self, device_id: str, planned, result) -> None:
        """At the end of a run: planned sensors it did not try to read (#26).

        One with a newer attempt was read by something else meanwhile."""
        for sensor_id, attempt_before in planned.items():
            if sensor_id in result.tried_sensors:
                continue
            try:
                sensor = self.sensor_manager.get_sensor(
                    device_id, sensor_id
                ) or self._find_sensor_by_stable_id(device_id, sensor_id)
                if (
                    sensor
                    and freshness.last_attempt(sensor) == attempt_before
                    and freshness.record_not_reached(sensor)
                ):
                    logger.warning(f"  Not reached: {sensor.friendly_name}")
                    await self._persist_failed_read(sensor)
            except Exception as e:
                logger.debug(f"  Could not record {sensor_id} as not reached: {e}")

    async def _record_capture_failures(
        self, device_id: str, sensor_ids, reason: str, result
    ) -> None:
        """Mark opted-in sensors failed when the whole capture failed (#26)."""
        now = freshness.utcnow()
        check = getattr(result, "reading_check", None)
        for sensor_id in sensor_ids or []:
            result.tried_sensors.add(sensor_id)
            result.age_labels.forget(sensor_id)
            if check:
                check.note_failure(sensor_id)
            try:
                sensor = self.sensor_manager.get_sensor(device_id, sensor_id)
                if not sensor:
                    sensor = self._find_sensor_by_stable_id(device_id, sensor_id)
                if sensor and freshness.record_failure(sensor, reason, now=now):
                    await self._persist_failed_read(sensor)
            except Exception as e:
                logger.debug(f"  Could not record failure for {sensor_id}: {e}")

    @staticmethod
    def _anchored_match(ui_elements, selector) -> ElementMatch:
        """Run an anchored selector (#27) and shape it like an ElementMatch."""
        resolved = anchored_selector.resolve(ui_elements or [], selector)
        if not resolved.found:
            return ElementMatch(
                found=False,
                method="anchored",
                confidence=0.0,
                message=f"anchored selector: {resolved.error}",
            )
        return ElementMatch(
            found=True,
            element=resolved.element,
            bounds=resolved.element.get("bounds"),
            method="anchored",
            confidence=1.0,
            message="",
        )

    @staticmethod
    def _content_desc_match(ui_elements, spec) -> ElementMatch:
        """The one element with this description (#27), as an ElementMatch."""
        element, reason = element_matcher.find_unique(ui_elements, spec)
        if element is None:
            return ElementMatch(
                found=False,
                method="content_desc_unique",
                message=f"content_desc: {reason}",
            )
        return ElementMatch(
            found=True,
            element=element,
            bounds=element.get("bounds"),
            method="content_desc_unique",
            confidence=1.0,
        )

    def _find_sensor_by_stable_id(self, current_device_id: str, sensor_id: str):
        """
        Try to find a sensor that may have been created on a different device port
        but belongs to the same physical device (matched by stable_device_id).
        """
        try:
            # Get stable_device_id for current device
            # This would need async but we'll do a simple lookup for now
            # Check all device sensors for matching sensor_id pattern
            device_list = self.sensor_manager.get_device_list()
            for device_id in device_list:
                sensors = self.sensor_manager.get_all_sensors(device_id)
                for sensor in sensors:
                    if sensor.sensor_id == sensor_id:
                        logger.info(
                            f"  Found sensor {sensor_id} on device {device_id} (current: {current_device_id})"
                        )
                        return sensor
            return None
        except Exception as e:
            logger.debug(f"  Error finding sensor by stable ID: {e}")
            return None

    async def _execute_validate_screen(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Validate screen by checking for expected UI element

        Args:
            validation_element should contain:
            {
                "text": "Expected Text",
                "class": "android.widget.TextView"  # optional
                "content_desc": "Whole description"  # optional (#27)
                "content_desc_pattern": "Regex for all of it"  # optional (#27)
            }
        """
        # validation_elements (#27): several elements, all required, checked
        # against ONE UI dump. validation_element alone works as before.
        expected = list(step.validation_elements or [])
        if step.validation_element:
            expected.insert(0, step.validation_element)
        if not expected:
            logger.error("  validate_screen step missing validation_element")
            return False

        logger.debug(f"  Validating screen for elements: {expected}")

        try:
            # One snapshot for every required element. A cached one can be a
            # fast dump without content_desc.
            needs_descriptions = any(
                element_matcher.uses_content_desc(spec) for spec in expected
            )
            ui_elements = await self.adb_bridge.get_ui_elements(
                device_id, **({"force_refresh": True} if needs_descriptions else {})
            )

            missing = [
                spec
                for spec in expected
                if not any(self._validation_matches(el, spec) for el in ui_elements)
            ]
            if missing:
                logger.warning(
                    f"  Screen validation failed: {len(missing)}/{len(expected)} "
                    f"elements not found: {missing}"
                )
                return False

            logger.debug(f"  Screen validation passed: found {len(expected)} element(s)")
            return True

        except Exception as e:
            logger.error(f"  Screen validation error: {e}", exc_info=True)
            return False

    @staticmethod
    def _validation_matches(element: Dict[str, Any], spec: Dict[str, Any]) -> bool:
        """Text is a case-insensitive substring match (as before); class exact.
        content_desc and content_desc_pattern cover the whole description (#27)."""
        if not element_matcher.content_desc_matches(element, spec):
            return False
        expected_text = spec.get("text")
        expected_class = spec.get("class")
        if expected_text:
            element_text = element.get("text", "") or ""
            if expected_text.lower() not in element_text.lower():
                return False
        if expected_class and expected_class != element.get("class", ""):
            return False
        # Neither text nor class (e.g. only resource_id): matched before,
        # keep that so existing flows behave the same.
        return True

    async def _execute_go_home(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Go to home screen"""
        logger.debug("  Going to home screen")
        await self.adb_bridge.keyevent(device_id, "KEYCODE_HOME")
        return True

    async def _execute_go_back(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Press back button"""
        if getattr(step, "target_screen_id", None):
            return await self._execute_learned_step(device_id, step, result)
        logger.debug("  Pressing back button")
        await self.adb_bridge.keyevent(device_id, "KEYCODE_BACK")
        return True

    # ========== Screen Power Control (Headless Mode) ==========

    async def _execute_wake_screen(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Wake the device screen"""
        logger.debug("  [Headless] Waking screen")
        return await self.adb_bridge.wake_screen(device_id)

    async def _execute_sleep_screen(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Put the device screen to sleep"""
        logger.debug("  [Headless] Sleeping screen")
        # Optional delay before sleep
        if step.duration:
            await asyncio.sleep(step.duration / 1000.0)
        return await self.adb_bridge.sleep_screen(device_id)

    async def _execute_ensure_screen_on(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Ensure screen is on before proceeding"""
        timeout = (
            step.duration or 3000
        )  # Use duration field for timeout, default 3000ms
        logger.debug(f"  [Headless] Ensuring screen is on (timeout: {timeout}ms)")
        success = await self.adb_bridge.ensure_screen_on(device_id, timeout_ms=timeout)
        if not success:
            result.error_message = f"Screen failed to wake after {timeout}ms"
            logger.warning(f"  [Headless] {result.error_message}")
        return success

    async def _execute_stitch_capture(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Capture and stitch multiple screenshots (for scrollable content)"""
        logger.debug("  Executing stitch capture")
        try:
            if self.screenshot_stitcher:
                # Use the screenshot stitcher for multi-screenshot capture
                stitched_result = await self.screenshot_stitcher.capture_stitched(
                    device_id,
                    max_scrolls=step.max_scrolls if hasattr(step, "max_scrolls") else 5,
                )
                if stitched_result:
                    result.captured_screenshots.append(
                        {
                            "type": "stitched",
                            "step_index": result.steps_completed,
                            "data": stitched_result,
                        }
                    )
                    return True
            else:
                logger.warning("  Screenshot stitcher not available")
                return False
        except Exception as e:
            logger.error(f"  Stitch capture failed: {e}")
            return False

    async def _execute_screenshot(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Capture a single screenshot at the current screen"""
        logger.debug("  Executing screenshot capture")
        try:
            # Capture screenshot
            screenshot_data = await self.adb_bridge.capture_screenshot(device_id)
            if screenshot_data:
                result.captured_screenshots.append(
                    {
                        "type": "screenshot",
                        "step_index": result.executed_steps,
                        "description": step.description or "Screenshot",
                        "expected_screen_id": getattr(step, "expected_screen_id", None),
                    }
                )
                logger.debug(f"  Screenshot captured successfully")
                return True
            else:
                logger.warning("  Screenshot capture returned no data")
                return False
        except Exception as e:
            logger.error(f"  Screenshot capture failed: {e}")
            return False

    async def _execute_conditional(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Conditional step (if/else branching)

        Condition types:
        - "element_exists:text=Hello" - Check if UI element with text exists
        - "element_exists:resource-id=button_ok" - Check by resource ID
        - "element_exists:content-desc=Start" - Whole accessibility description
        - "element_exists:content-desc~=Start.*" - Regex for the whole description
        - "var:counter>5" - Compare variable value
        - "var:status==success" - String comparison
        - "screen_activity:MainActivity" - Check current activity
        """
        if not step.condition:
            logger.warning("  Conditional step missing condition")
            return False

        logger.debug(f"  Evaluating condition: {step.condition}")

        try:
            condition_met = await self._evaluate_condition(device_id, step.condition)
            logger.debug(f"  Condition result: {condition_met}")

            # Execute appropriate branch
            if condition_met and step.true_steps:
                logger.debug(f"  Executing true branch ({len(step.true_steps)} steps)")
                for nested_step in step.true_steps:
                    success = await self._execute_single_step(
                        device_id, nested_step, result
                    )
                    if not success and step.retry_on_failure:
                        return False
            elif not condition_met and step.false_steps:
                logger.debug(
                    f"  Executing false branch ({len(step.false_steps)} steps)"
                )
                for nested_step in step.false_steps:
                    success = await self._execute_single_step(
                        device_id, nested_step, result
                    )
                    if not success and step.retry_on_failure:
                        return False

            return True

        except (LoopControlSignal, strict_tap.StrictTapError):
            # break_loop / continue_loop belong to the enclosing loop (#28).
            # A failed strict tap ends everything around it (#27).
            raise
        except Exception as e:
            logger.error(f"  Conditional evaluation failed: {e}")
            return False

    async def _evaluate_condition(self, device_id: str, condition: str) -> bool:
        """
        Evaluate a condition expression

        Supported formats:
        - element_exists:text=Hello
        - element_exists:resource-id=btn_ok
        - element_exists:content-desc=Start (whole description)
        - element_exists:content-desc~=Start.* (regex, whole description)
        - var:name==value
        - var:count>5
        - screen_activity:MainActivity
        """
        try:
            if condition.startswith("element_exists:"):
                # Check if UI element exists
                criteria = condition[15:]  # Remove prefix
                key, value = criteria.split("=", 1)

                desc_spec = element_matcher.condition_spec(condition)
                if desc_spec:
                    # A cached dump can be a fast one without content_desc
                    ui_elements = await self.adb_bridge.get_ui_elements(
                        device_id, force_refresh=True
                    )
                    return any(
                        element_matcher.content_desc_matches(elem, desc_spec)
                        for elem in ui_elements
                    )

                ui_elements = await self.adb_bridge.get_ui_elements(device_id)

                for elem in ui_elements:
                    if key == "text" and elem.get("text") == value:
                        return True
                    elif key == "resource-id" and value:
                        resource_id = elem.get("resource_id") or ""
                        if value in (resource_id, resource_id.split(":id/")[-1]):
                            return True
                    elif key == "class" and elem.get("class") == value:
                        return True
                return False

            elif condition.startswith("var:"):
                # Variable comparison
                expr = condition[4:]  # Remove prefix
                return self._evaluate_variable_expression(expr)

            elif condition.startswith("screen_activity:"):
                # Check current activity
                expected = condition[16:]
                current = await self.adb_bridge.get_current_activity(device_id)
                return expected in current

            else:
                # Try as simple variable expression
                return self._evaluate_variable_expression(condition)

        except Exception as e:
            logger.error(f"  Condition evaluation error: {e}")
            return False

    def _evaluate_variable_expression(self, expr: str) -> bool:
        """Evaluate a simple variable expression like 'count>5' or 'status==done'"""
        import re

        # Parse comparison operators
        for op in ["==", "!=", ">=", "<=", ">", "<"]:
            if op in expr:
                parts = expr.split(op, 1)
                if len(parts) == 2:
                    var_name = parts[0].strip()
                    compare_value = parts[1].strip()

                    # Get variable value
                    var_value = self._variable_context.get(var_name)
                    if var_value is None:
                        return False

                    # Try numeric comparison
                    try:
                        var_num = float(var_value)
                        compare_num = float(compare_value)

                        if op == "==":
                            return var_num == compare_num
                        elif op == "!=":
                            return var_num != compare_num
                        elif op == ">=":
                            return var_num >= compare_num
                        elif op == "<=":
                            return var_num <= compare_num
                        elif op == ">":
                            return var_num > compare_num
                        elif op == "<":
                            return var_num < compare_num
                    except (ValueError, TypeError):
                        # Fall back to string comparison
                        var_str = str(var_value)
                        if op == "==":
                            return var_str == compare_value
                        elif op == "!=":
                            return var_str != compare_value

        # Check for truthy value of variable
        return bool(self._variable_context.get(expr))

    async def _execute_single_step(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Execute a single step using the step handlers.

        Used for nested steps in conditionals and loops.

        Args:
            device_id: Device ID
            step: FlowStep to execute
            result: FlowExecutionResult to update

        Returns:
            True if step succeeded, False otherwise
        """
        if result.launch_failed:
            # An earlier nested launch missed its screen: do nothing else
            return False

        handler = self.step_handlers.get(step.step_type)
        if not handler:
            logger.error(f"  Unknown nested step type: {step.step_type}")
            return False

        try:
            return await handler(device_id, step, result)
        except (LoopControlSignal, strict_tap.StrictTapError):
            # Loop control is not a failure: let it reach the enclosing loop
            # (#28). A failed strict tap must not be skipped over (#27).
            raise
        except Exception as e:
            logger.error(f"  Nested step {step.step_type} failed: {e}")
            return False

    # ============================================================================
    # State Validation Methods (Phase 8 - Hybrid XML + Activity + Screenshot)
    # ============================================================================

    async def _validate_state_and_recover(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Validate device state before executing step, with recovery on mismatch

        Hybrid validation strategy (in order of preference):
        1. XML UI Elements - Most reliable
        2. Activity Name - Fast and accurate
        3. Screenshot Similarity - Fallback only

        Args:
            device_id: Device ID
            step: Step with expected state info
            result: Execution result object

        Returns:
            True if state matches or was recovered, False otherwise
        """
        logger.debug(f"  [StateValidation] Checking state for {step.step_type}")

        # Attempt state validation
        state_valid, match_score = await self._validate_state_hybrid(device_id, step)

        if state_valid:
            logger.debug(f"  [StateValidation] State valid (score: {match_score:.2f})")
            return True

        # State mismatch detected
        logger.warning(
            f"  [StateValidation] State mismatch detected (score: {match_score:.2f}, threshold: {step.state_match_threshold:.2f})"
        )

        # Attempt recovery
        recovery_success = await self._recover_from_state_mismatch(device_id, step)

        if recovery_success:
            # Re-validate after recovery
            state_valid, match_score = await self._validate_state_hybrid(
                device_id, step
            )
            if state_valid:
                logger.info(
                    f"  [StateValidation] State recovered successfully (score: {match_score:.2f})"
                )
                return True
            else:
                logger.error(
                    f"  [StateValidation] State recovery failed (score: {match_score:.2f})"
                )
                return False
        else:
            logger.error(f"  [StateValidation] Recovery action failed")
            return False

    async def _validate_state_hybrid(
        self, device_id: str, step: FlowStep
    ) -> tuple[bool, float]:
        """
        Hybrid state validation using XML UI + Activity + Screenshot

        Returns:
            (is_valid, confidence_score)
        """
        confidence_scores = []

        # Strategy 1: XML UI Elements (Most reliable)
        if step.expected_ui_elements and len(step.expected_ui_elements) > 0:
            try:
                ui_elements = await self.adb_bridge.get_ui_elements(device_id)
                matched_count = 0

                for expected_elem in step.expected_ui_elements:
                    expected_text = expected_elem.get("text")
                    expected_class = expected_elem.get("class")
                    expected_resource_id = self._spec_resource_id(expected_elem)

                    # Search for matching element
                    for elem in ui_elements:
                        if expected_text and elem.get("text") == expected_text:
                            matched_count += 1
                            break
                        if expected_class and elem.get("class") == expected_class:
                            if expected_resource_id:
                                if elem.get("resource_id") == expected_resource_id:
                                    matched_count += 1
                                    break
                            else:
                                matched_count += 1
                                break

                ui_match_score = matched_count / len(step.expected_ui_elements)
                confidence_scores.append(ui_match_score)

                logger.debug(
                    f"  [StateValidation] UI Elements: {matched_count}/{len(step.expected_ui_elements)} matched (score: {ui_match_score:.2f})"
                )

                # If UI element match is strong, we can skip other checks
                if matched_count >= step.ui_elements_required:
                    return (True, ui_match_score)

            except Exception as e:
                logger.debug(f"  [StateValidation] UI element check failed: {e}")

        # Strategy 2: Activity Name (Fast and accurate)
        # Check expected_activity (explicit) or screen_activity (from recording)
        expected_act = step.expected_activity or step.screen_activity
        if expected_act:
            try:
                # Retry up to 3 times if activity is empty (transient null during transitions)
                current_activity = ""
                for retry in range(3):
                    current_activity = await self.adb_bridge.get_current_activity(
                        device_id
                    )
                    if current_activity:
                        break
                    if retry < 2:
                        logger.debug(
                            f"  [StateValidation] Activity empty, retrying ({retry + 1}/3)..."
                        )
                        await asyncio.sleep(0.3)  # Brief delay for focus to settle

                # If still empty after retries, skip activity validation (don't fail)
                if not current_activity:
                    logger.debug(
                        f"  [StateValidation] Could not determine current activity, skipping activity check"
                    )
                    # Don't add score - let other validation methods decide
                else:
                    # Match can be exact or just the activity name part (after /)
                    activity_match = False
                    if current_activity == expected_act:
                        activity_match = True
                    else:
                        # Try matching just the activity name (e.g., ".MainActivity" vs "com.app/.MainActivity")
                        current_name = (
                            current_activity.split("/")[-1]
                            if "/" in current_activity
                            else current_activity
                        )
                        expected_name = (
                            expected_act.split("/")[-1]
                            if "/" in expected_act
                            else expected_act
                        )
                        if current_name == expected_name:
                            activity_match = True
                        # Also try matching full package/activity format
                        elif "/" in expected_act and "/" in current_activity:
                            # Compare just the activity class name
                            curr_class = current_activity.split("/")[-1].split(".")[-1]
                            exp_class = expected_act.split("/")[-1].split(".")[-1]
                            if curr_class == exp_class:
                                activity_match = True

                    activity_score = 1.0 if activity_match else 0.0
                    confidence_scores.append(activity_score)

                    logger.debug(
                        f"  [StateValidation] Activity: {current_activity} vs {expected_act} (match: {activity_match})"
                    )

                    if activity_match:
                        return (True, activity_score)

            except Exception as e:
                logger.debug(f"  [StateValidation] Activity check failed: {e}")

        # Strategy 3: Screenshot Similarity (Fallback)
        if step.expected_screenshot:
            try:
                screenshot_match_score = await self._compare_screenshots(
                    device_id, step.expected_screenshot
                )
                confidence_scores.append(screenshot_match_score)

                logger.debug(
                    f"  [StateValidation] Screenshot similarity: {screenshot_match_score:.2f}"
                )

            except Exception as e:
                logger.debug(f"  [StateValidation] Screenshot check failed: {e}")

        # Calculate overall confidence
        if len(confidence_scores) == 0:
            logger.warning(f"  [StateValidation] No validation criteria available")
            return (True, 1.0)  # No criteria = assume valid

        avg_score = sum(confidence_scores) / len(confidence_scores)
        is_valid = avg_score >= step.state_match_threshold

        return (is_valid, avg_score)

    async def _calculate_screenshot_similarity(
        self, device_id: str, expected_screenshot_b64: str
    ) -> float:
        """
        Calculate similarity score between current screen and expected screenshot.
        Uses OpenCV histogram comparison if available, falls back to PIL histogram.

        Args:
            device_id: Device ID
            expected_screenshot_b64: Base64 encoded expected screenshot

        Returns:
            Similarity score (0.0-1.0)
        """
        try:
            import base64
            import numpy as np
            from PIL import Image, ImageStat
            import io
            from services.feature_manager import get_feature_manager

            feature_manager = get_feature_manager()
            cv2_available = feature_manager.is_enabled("real_icons_enabled")

            # Capture current screenshot
            current_screenshot = await self.adb_bridge.capture_screenshot(device_id)

            # Decode expected screenshot
            expected_bytes = base64.b64decode(expected_screenshot_b64)
            expected_image = Image.open(io.BytesIO(expected_bytes))

            # Resize if dimensions don't match
            if current_screenshot.size != expected_image.size:
                expected_image = expected_image.resize(current_screenshot.size)

            if cv2_available:
                try:
                    import cv2

                    # Convert to OpenCV format (BGR)
                    current_np = cv2.cvtColor(
                        np.array(current_screenshot), cv2.COLOR_RGB2BGR
                    )
                    expected_np = cv2.cvtColor(
                        np.array(expected_image), cv2.COLOR_RGB2BGR
                    )

                    # Calculate histograms
                    current_hist = cv2.calcHist(
                        [current_np],
                        [0, 1, 2],
                        None,
                        [8, 8, 8],
                        [0, 256, 0, 256, 0, 256],
                    )
                    expected_hist = cv2.calcHist(
                        [expected_np],
                        [0, 1, 2],
                        None,
                        [8, 8, 8],
                        [0, 256, 0, 256, 0, 256],
                    )

                    # Normalize histograms
                    cv2.normalize(current_hist, current_hist)
                    cv2.normalize(expected_hist, expected_hist)

                    # Compare histograms using correlation method
                    similarity_score = cv2.compareHist(
                        current_hist, expected_hist, cv2.HISTCMP_CORREL
                    )

                    # Correlation returns -1 to 1, normalize to 0 to 1
                    normalized_score = (similarity_score + 1) / 2.0
                    return float(normalized_score)
                except Exception as e:
                    logger.warning(
                        f"  [StateValidation] OpenCV comparison failed, falling back to PIL: {e}"
                    )

            # PIL Fallback: Mean squared error of histograms
            # This is simpler but effective for basic "is it the same screen" checks
            h1 = current_screenshot.histogram()
            h2 = expected_image.histogram()

            # Root mean square error
            from math import sqrt

            rms = sqrt(sum((a - b) ** 2 for a, b in zip(h1, h2)) / len(h1))

            # Normalize to 0-1 (heuristic: 0 is identical, >30 is very different)
            # This is a rough approximation
            normalized_score = max(0.0, 1.0 - (rms / 1000.0))
            return float(normalized_score)

        except Exception as e:
            logger.error(f"  [StateValidation] Screenshot comparison failed: {e}")
            return 0.0

    async def _recover_from_state_mismatch(
        self, device_id: str, step: FlowStep
    ) -> bool:
        """
        Attempt to recover from state mismatch using smart navigation

        Recovery strategy (in order):
        1. Smart Navigation - Try to navigate from current screen using learned graph
        2. Restart + Navigate - Restart app and navigate from home screen
        3. Fallback - Use simple restart (goes to home only)

        Recovery actions:
        - force_restart_app: Try smart nav first, then restart and navigate
        - skip_step: Skip this step (return success)
        - fail: Fail immediately

        Args:
            device_id: Device ID
            step: Step with recovery action

        Returns:
            True if recovery succeeded, False otherwise
        """
        logger.info(f"  [StateValidation] Attempting recovery: {step.recovery_action}")

        try:
            if step.recovery_action == "force_restart_app":
                # Get package name from step context
                package = (
                    step.package
                    or step.screen_package
                    or getattr(step, "_package_context", None)
                )

                if not package:
                    logger.error(
                        "  [StateValidation] Cannot recover: no package name available"
                    )
                    return False

                # Phase 9: Smart Navigation Recovery
                # Strategy 1: Try to navigate from current screen if we know the target
                if step.expected_screen_id and step.navigation_required:
                    logger.info(
                        f"  [StateValidation] Trying smart navigation to {step.expected_screen_id[:8]}..."
                    )
                    nav_success = await self._navigate_to_screen(
                        device_id, step.expected_screen_id, package
                    )
                    if nav_success:
                        logger.info("  [StateValidation] Smart navigation succeeded")
                        return True
                    logger.warning(
                        "  [StateValidation] Smart navigation failed, trying restart + navigate"
                    )

                # Strategy 2: Restart app and navigate from home
                logger.debug(f"  [StateValidation] Force stopping {package}")
                await self.adb_bridge.stop_app(device_id, package)
                await asyncio.sleep(1)

                logger.debug(f"  [StateValidation] Relaunching {package}")
                await self.adb_bridge.launch_app(device_id, package)
                await asyncio.sleep(3)  # Wait for app to load

                # If we have a target screen, try to navigate from home
                if step.expected_screen_id:
                    graph = self.navigation_manager.get_graph(package)
                    if (
                        graph
                        and graph.home_screen_id
                        and graph.home_screen_id != step.expected_screen_id
                    ):
                        logger.info(
                            f"  [StateValidation] Navigating from home to target screen"
                        )
                        path = learned_path.find_path(
                            self.navigation_manager,
                            package,
                            graph.home_screen_id,
                            step.expected_screen_id,
                        )
                        if path and not await learned_path.replay(
                            self.adb_bridge,
                            self.navigation_manager,
                            device_id,
                            package,
                            path,
                        ):
                            # The state is validated again after recovery
                            logger.warning(
                                "  [StateValidation] Navigation from home failed"
                            )

                return True

            elif step.recovery_action == "skip_step":
                logger.warning(
                    f"  [StateValidation] Skipping step due to state mismatch"
                )
                return True  # Treat as success (skip step)

            elif step.recovery_action == "fail":
                logger.error(f"  [StateValidation] Failing due to state mismatch")
                return False

            else:
                logger.warning(
                    f"  [StateValidation] Unknown recovery action: {step.recovery_action}"
                )
                return False

        except Exception as e:
            logger.error(f"  [StateValidation] Recovery failed: {e}", exc_info=True)
            return False

    # ============================================================================
    # Navigation Learning Integration (Phase 9)
    # ============================================================================

    async def _navigate_to_screen(
        self, device_id: str, target_screen_id: str, package: str
    ) -> bool:
        """
        Navigate from current screen to target screen using learned navigation graph

        Strategy:
        1. Identify current screen
        2. Find path in navigation graph
        3. Follow it, checking every screen and element (see learned_path.py)
        4. Without a path, restart the app and try from home

        Args:
            device_id: Device ID
            target_screen_id: Target screen ID to navigate to
            package: App package name

        Returns:
            True if navigation succeeded
        """
        logger.info(f"[Navigation] Navigating to screen {target_screen_id[:8]}...")

        try:
            screen = await learned_path.read_screen(
                self.adb_bridge, device_id, package
            )
            if screen and screen.screen_id == target_screen_id:
                logger.info("[Navigation] Already on target screen")
                return True

            path = screen and learned_path.find_best_path(
                self.navigation_manager,
                package,
                screen,
                lambda screen_id, _: screen_id == target_screen_id,
            )
            if not path:
                logger.warning(
                    f"[Navigation] No path found to {target_screen_id[:8]}..."
                )
                # Try from home screen as fallback
                return await self._navigate_via_home(
                    device_id, target_screen_id, package
                )

            logger.info(f"[Navigation] Found path with {path.hop_count} steps")
            return await learned_path.replay(
                self.adb_bridge, self.navigation_manager, device_id, package, path
            )

        except Exception as e:
            logger.error(f"[Navigation] Navigation failed: {e}", exc_info=True)
            return False

    async def _navigate_via_home(
        self, device_id: str, target_screen_id: str, package: str
    ) -> bool:
        """
        Navigate to target by first going to home screen

        Args:
            device_id: Device ID
            target_screen_id: Target screen ID
            package: App package name

        Returns:
            True if navigation succeeded
        """
        logger.info("[Navigation] Attempting navigation via home screen...")

        graph = self.navigation_manager.get_graph(package)
        if not graph or not graph.home_screen_id:
            logger.warning("[Navigation] No home screen known for this app")
            return False

        # Restart app to get to home screen
        logger.debug(f"[Navigation] Restarting {package} to reach home screen")
        await self.adb_bridge.stop_app(device_id, package)
        await asyncio.sleep(1)
        await self.adb_bridge.launch_app(device_id, package)
        await asyncio.sleep(3)

        # Now try to navigate from home
        home_screen_id = graph.home_screen_id
        if home_screen_id == target_screen_id:
            logger.info("[Navigation] Target is home screen, already there")
            return True

        path = learned_path.find_path(
            self.navigation_manager, package, home_screen_id, target_screen_id
        )
        if not path:
            logger.warning("[Navigation] No path found from home to target")
            return False

        return await learned_path.replay(
            self.adb_bridge, self.navigation_manager, device_id, package, path
        )

    # ============================================================================
    # Known Starting Point - Ensures Consistent Flow Execution
    # ============================================================================

    def _get_target_package(self, flow: SensorCollectionFlow) -> Optional[str]:
        """
        Get the target package for a flow.
        Looks for LAUNCH_APP steps or screen_package in first step.

        Args:
            flow: Flow to analyze

        Returns:
            Package name or None
        """
        # Strategy 1: Find first LAUNCH_APP step
        for step in flow.steps:
            if step.step_type == FlowStepType.LAUNCH_APP and step.package:
                return step.package

        # Strategy 2: Check first step's screen_package
        if flow.steps and flow.steps[0].screen_package:
            return flow.steps[0].screen_package

        # Strategy 3: Check first step's package field
        if flow.steps and flow.steps[0].package:
            return flow.steps[0].package

        return None

    def _get_first_expected_activity(self, flow: SensorCollectionFlow) -> Optional[str]:
        """
        Get the expected activity for the first screen-dependent step.

        This finds the first step that requires being on a specific screen
        (e.g., capture_sensors, tap, swipe with screen_activity set).

        Args:
            flow: Flow to analyze

        Returns:
            Activity name or None
        """
        screen_dependent_types = {
            FlowStepType.CAPTURE_SENSORS,
            FlowStepType.TAP,
            FlowStepType.SWIPE,
            FlowStepType.TEXT,
            FlowStepType.VALIDATE_SCREEN,
        }

        for step in flow.steps:
            # Skip launch/wait steps - they don't require specific screens
            if step.step_type in {FlowStepType.LAUNCH_APP, FlowStepType.WAIT}:
                continue

            # Check if step has expected screen
            if step.step_type in screen_dependent_types:
                activity = step.screen_activity or step.expected_activity
                if activity:
                    logger.debug(f"[FlowExecutor] First expected activity: {activity}")
                    return activity

        return None

    async def _ensure_known_starting_point(
        self,
        device_id: str,
        package_name: str,
        expected_first_activity: str = None,
        result: Optional[FlowExecutionResult] = None,
    ) -> bool:
        """
        Ensure a known starting point for consistent flow execution.

        This method:
        1. Goes to home screen (clean slate)
        2. Waits briefly for home to settle
        3. Launches the target app fresh
        4. Waits for app to load
        5. If expected_first_activity is specified, navigates to it if needed

        This ensures every flow execution starts from the same state,
        preventing issues caused by the app being in an unexpected screen.

        Args:
            device_id: Device ID
            package_name: Package name to launch
            expected_first_activity: Optional specific activity the first step expects
            result: Gets launch_failed set if the app could not be launched

        Returns:
            True if initialization succeeded
        """
        try:
            # Step 1: Go to home screen for clean slate
            logger.debug(f"  [Init] Going to home screen...")
            await self.adb_bridge.keyevent(device_id, "KEYCODE_HOME")
            await asyncio.sleep(0.8)  # Wait for home screen to settle

            # Step 2: Force stop to avoid resuming stale state
            try:
                await self.adb_bridge.stop_app(device_id, package_name)
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.debug(f"  [Init] Could not force-stop {package_name}: {e}")

            # Step 3: Launch the app fresh
            logger.debug(f"  [Init] Launching {package_name}...")
            success = await self.adb_bridge.launch_app(device_id, package_name)

            if not success:
                logger.error(f"  [Init] Failed to launch {package_name}")
                if result:
                    result.launch_failed = True
                return False

            await asyncio.sleep(2.5)  # Wait for app to fully load

            # Step 4: Verify we're in the right app
            current_activity = await self.adb_bridge.get_current_activity(device_id)
            current_package = (
                current_activity.split("/")[0]
                if current_activity and "/" in current_activity
                else current_activity
            )

            if current_package != package_name:
                logger.warning(
                    f"  [Init] Expected {package_name} but got {current_package}"
                )
                return False

            logger.info(
                f"  [Init] Successfully launched {package_name} (activity: {current_activity})"
            )

            # Step 5: If specific activity expected, check and navigate if needed
            if expected_first_activity:
                expected_name = (
                    expected_first_activity.split("/")[-1]
                    if "/" in expected_first_activity
                    else expected_first_activity
                )
                current_name = (
                    current_activity.split("/")[-1]
                    if "/" in current_activity
                    else current_activity
                )

                if not self._activity_matches(
                    current_activity, expected_first_activity
                ):
                    logger.warning(
                        f"  [Init] On {current_name}, need {expected_name} - attempting navigation"
                    )

                    navigation_success = await self._navigate_to_expected_screen(
                        device_id,
                        package_name,
                        current_activity,
                        expected_first_activity,
                    )

                    if navigation_success:
                        logger.info(
                            f"  [Init] Successfully navigated to {expected_name}"
                        )
                    else:
                        logger.warning(
                            f"  [Init] Could not navigate to {expected_name}, flow may fail"
                        )

            return True

        except Exception as e:
            logger.error(f"  [Init] Failed to ensure starting point: {e}")
            return False

    async def _reset_app_state(self, device_id: str, package_name: str) -> bool:
        """
        Reset app state without launching the app.
        Used before a launch_app step to ensure a clean start.
        """
        try:
            logger.debug("  [Init] Going to home screen...")
            await self.adb_bridge.keyevent(device_id, "KEYCODE_HOME")
            await asyncio.sleep(0.8)

            try:
                await self.adb_bridge.stop_app(device_id, package_name)
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.debug(f"  [Init] Could not force-stop {package_name}: {e}")

            return True
        except Exception as e:
            logger.warning(f"  [Init] Failed to reset app state: {e}")
            return False

    async def _navigate_to_expected_screen(
        self,
        device_id: str,
        package_name: str,
        current_activity: str,
        expected_activity: str,
    ) -> bool:
        """
        Navigate from current screen to expected screen using multiple fallback strategies.

        Strategies (in order):
        1. Learned navigation path, checked at every step (see learned_path.py)
        2. Back button, if the target is the app's home screen
        3. Launch the expected activity directly

        Never tap a guessed position here. In a car app it can hit a real
        control, such as starting the climate.

        Args:
            device_id: Device ID
            package_name: App package name
            current_activity: Current activity (full or short name)
            expected_activity: Expected activity (full or short name)

        Returns:
            True if navigation succeeded
        """
        expected_name = (
            expected_activity.split("/")[-1]
            if "/" in expected_activity
            else expected_activity
        )
        # Strategy 1: Navigation graph with UI-based screen ID
        logger.debug(f"  [Nav] Strategy 1: Navigation graph lookup")
        try:

            def is_expected(shown) -> bool:
                return learned_path.same_activity(
                    shown.activity, expected_activity, package_name
                )

            screen = await learned_path.read_screen(
                self.adb_bridge, device_id, package_name
            )
            path = screen and learned_path.find_best_path(
                self.navigation_manager,
                package_name,
                screen,
                lambda _, node: is_expected(node),
            )
            if path:
                logger.info(f"  [Nav] Found path with {len(path.transitions)} steps")
                if await learned_path.replay(
                    self.adb_bridge,
                    self.navigation_manager,
                    device_id,
                    package_name,
                    path,
                    is_expected,
                ):
                    return True
        except Exception as e:
            logger.debug(f"  [Nav] Strategy 1 failed: {e}")

        # Strategy 2: Check if target is the home screen - try Home key or back navigation
        logger.debug(f"  [Nav] Strategy 2: Home/Back navigation")
        try:
            graph = self.navigation_manager.get_graph(package_name)
            is_target_home = False
            if graph and graph.home_screen_id:
                home_screen = graph.screens.get(graph.home_screen_id)
                if (
                    home_screen
                    and home_screen.activity
                    and expected_name in home_screen.activity
                ):
                    is_target_home = True

            if is_target_home:
                # Try pressing Back repeatedly to return to home (max 3 times)
                logger.info(f"  [Nav] Target is home screen, trying Back navigation")
                for i in range(3):
                    await self.adb_bridge.keyevent(device_id, "KEYCODE_BACK")
                    await asyncio.sleep(0.8)

                    new_activity = await self.adb_bridge.get_current_activity(device_id)
                    if self._activity_matches(new_activity, expected_activity):
                        return True

                    # Check if we're still in the same app
                    new_pkg = (
                        new_activity.split("/")[0]
                        if new_activity and "/" in new_activity
                        else new_activity
                    )
                    if new_pkg != package_name:
                        # Exited app, relaunch
                        await self.adb_bridge.launch_app(device_id, package_name)
                        await asyncio.sleep(1.5)
                        new_activity = await self.adb_bridge.get_current_activity(
                            device_id
                        )
                        if self._activity_matches(new_activity, expected_activity):
                            return True
                        break
        except Exception as e:
            logger.debug(f"  [Nav] Strategy 2 failed: {e}")

        # Strategy 3: Launch the expected activity directly
        logger.debug(f"  [Nav] Strategy 3: Launch specific activity")
        try:
            # Build activity intent command
            full_activity = expected_activity
            if "/" not in full_activity:
                full_activity = f"{package_name}/{expected_activity}"

            # Try starting specific activity
            await self.adb_bridge.start_activity(device_id, full_activity)

            await asyncio.sleep(1.5)

            new_activity = await self.adb_bridge.get_current_activity(device_id)
            if self._activity_matches(new_activity, expected_activity):
                return True
        except Exception as e:
            logger.debug(f"  [Nav] Strategy 3 failed: {e}")

        # All strategies failed
        logger.warning(f"  [Nav] All navigation strategies failed")
        return False

    # ============================================================================
    # Utility Methods
    # ============================================================================

    async def execute_flow_on_demand(
        self, flow_id: str, device_id: str, triggered_by: str = "manual"
    ) -> FlowExecutionResult:
        """
        Execute a flow on-demand (outside scheduler)

        Args:
            flow_id: Flow ID to execute
            device_id: Device ID
            triggered_by: Source that triggered the execution (manual, api, test)

        Returns:
            FlowExecutionResult
        """
        flow = self.flow_manager.get_flow(device_id, flow_id)
        if not flow:
            raise ValueError(f"Flow {flow_id} not found")

        # Execute without scheduler lock (caller must ensure no conflicts)
        return await self.execute_flow(flow, triggered_by=triggered_by)

    def _get_sensor_name(self, device_id: str, sensor_id: str) -> str:
        """Get friendly name for a sensor ID"""
        try:
            sensor = self.sensor_manager.get_sensor(device_id, sensor_id)
            if sensor:
                return sensor.friendly_name
        except Exception:
            pass
        # Fallback to sensor ID
        return sensor_id

    def get_supported_step_types(self) -> list:
        """Get list of supported step types"""
        return list(self.step_handlers.keys())

    # ============================================================================
    # Phase 9: Advanced Flow Control (Loops, Variables)
    # ============================================================================

    async def _execute_loop(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Execute a loop step - repeat nested steps N times

        Supports:
        - Fixed iterations: iterations=5
        - Loop variable: loop_variable="i" sets ${i} to current iteration (0-indexed)
        - break_loop / continue_loop anywhere in the body, including inside
          conditionals. They apply to the nearest enclosing loop.
        """
        iterations = step.iterations or 1
        loop_steps = step.loop_steps or []

        if not loop_steps:
            logger.warning("  Loop step has no nested steps")
            return True

        logger.debug(
            f"  Executing loop: {iterations} iterations, {len(loop_steps)} steps each"
        )

        for i in range(iterations):
            # Set loop variable if specified
            if step.loop_variable:
                self._variable_context[step.loop_variable] = i
                logger.debug(
                    f"    Loop iteration {i + 1}/{iterations} (${step.loop_variable}={i})"
                )
            else:
                logger.debug(f"    Loop iteration {i + 1}/{iterations}")

            # Execute nested steps
            for nested_step in loop_steps:
                try:
                    # break_loop / continue_loop raise a LoopControlSignal, also
                    # from inside nested conditionals, caught below.
                    success = await self._execute_single_step(
                        device_id, nested_step, result
                    )

                    if not success:
                        if step.retry_on_failure:
                            logger.warning(f"    Loop step failed at iteration {i + 1}")
                            return False
                        # Otherwise continue to next step

                except LoopBreakException:
                    logger.debug(f"    Breaking out of loop at iteration {i + 1}")
                    return True
                except LoopContinueException:
                    logger.debug(f"    Continuing to next iteration from {i + 1}")
                    break

        logger.debug(f"  Loop completed all {iterations} iterations")
        return True

    async def _execute_set_variable(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """
        Set a variable in the execution context

        Supports:
        - Static value: variable_value="hello"
        - Variable reference: variable_value="${other_var}"
        - Captured sensor value: variable_value="${sensor:my_sensor}"
        - Last extracted text: variable_value="${last_extracted}"
        """
        if not step.variable_name:
            logger.warning("  set_variable step missing variable_name")
            return False

        value = step.variable_value or ""

        # Substitute variable references in the value
        resolved_value = self._substitute_variables(value, result)

        self._variable_context[step.variable_name] = resolved_value
        logger.debug(f"  Set variable: ${step.variable_name} = {resolved_value}")

        return True

    async def _execute_increment(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Increment a numeric variable by specified amount"""
        if not step.variable_name:
            logger.warning("  increment step missing variable_name")
            return False

        current = self._variable_context.get(step.variable_name, 0)
        increment_by = step.increment_by or 1

        try:
            new_value = float(current) + increment_by
            # Keep as int if possible
            if new_value == int(new_value):
                new_value = int(new_value)
            self._variable_context[step.variable_name] = new_value
            logger.debug(f"  Incremented: ${step.variable_name} = {new_value}")
            return True
        except (ValueError, TypeError):
            logger.error(
                f"  Cannot increment non-numeric variable: ${step.variable_name}"
            )
            return False

    async def _execute_break_loop(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Break out of current loop - handled by _execute_loop"""
        logger.debug("  Break loop signal")
        raise LoopBreakException()

    async def _execute_continue_loop(
        self, device_id: str, step: FlowStep, result: FlowExecutionResult
    ) -> bool:
        """Continue to next loop iteration - handled by _execute_loop"""
        logger.debug("  Continue loop signal")
        raise LoopContinueException()

    def _substitute_variables(self, text: str, result: FlowExecutionResult) -> str:
        """
        Substitute variable references in text

        Patterns:
        - ${var_name} - Get variable from context
        - ${sensor:sensor_id} - Get captured sensor value
        - ${last_extracted} - Last extracted text value
        """
        import re

        if not text or "${" not in text:
            return text

        def replace_var(match):
            var_ref = match.group(1)

            # Sensor reference
            if var_ref.startswith("sensor:"):
                sensor_id = var_ref[7:]
                return str(result.captured_sensors.get(sensor_id, ""))

            # Last extracted
            if var_ref == "last_extracted":
                return str(self._variable_context.get("_last_extracted", ""))

            # Regular variable
            return str(self._variable_context.get(var_ref, ""))

        return re.sub(r"\$\{([^}]+)\}", replace_var, text)

    def clear_variable_context(self):
        """Clear all variables (called at start of each flow)"""
        self._variable_context.clear()

    def get_variable(self, name: str) -> Any:
        """Get a variable value"""
        return self._variable_context.get(name)

    def set_variable(self, name: str, value: Any):
        """Set a variable value"""
        self._variable_context[name] = value


# Custom exceptions for loop control flow
class LoopControlSignal(Exception):
    """Base for loop control signals. Not an error: nested handlers re-raise it
    so it reaches the nearest enclosing loop. Outside any loop it surfaces as a
    failed step."""


class LoopBreakException(LoopControlSignal):
    """Signal to break out of current loop"""

    def __init__(self):
        super().__init__("break_loop used outside a loop")


class LoopContinueException(LoopControlSignal):
    """Signal to continue to next loop iteration"""

    def __init__(self):
        super().__init__("continue_loop used outside a loop")
