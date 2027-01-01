"""
Visual Mapper - Flow Models (Phase 8)
Advanced sensor collection flows for efficient multi-sensor capture
"""

from typing import Optional, Set, List, Dict, Any, Literal, Tuple
from pydantic import BaseModel, Field, ConfigDict, model_validator
from datetime import datetime

from utils import element_matcher, reading_check


class FlowStepType(str):
    """Types of steps in a flow"""

    LAUNCH_APP = "launch_app"
    WAIT = "wait"
    TAP = "tap"
    SWIPE = "swipe"
    TEXT = "text"
    KEYEVENT = "keyevent"
    EXECUTE_ACTION = "execute_action"
    COMPARE_SENSORS = "compare_sensors"  # Hold readings back unless others agree
    CAPTURE_SENSORS = "capture_sensors"
    VALIDATE_SCREEN = "validate_screen"
    GO_HOME = "go_home"
    GO_BACK = "go_back"
    CONDITIONAL = "conditional"
    PULL_REFRESH = "pull_refresh"
    RESTART_APP = "restart_app"
    STITCH_CAPTURE = "stitch_capture"
    SCREENSHOT = "screenshot"  # Capture screenshot at current screen
    # Screen power control (headless mode)
    WAKE_SCREEN = "wake_screen"
    SLEEP_SCREEN = "sleep_screen"
    ENSURE_SCREEN_ON = "ensure_screen_on"
    # Phase 9: Advanced flow control
    LOOP = "loop"  # Repeat nested steps N times
    SET_VARIABLE = "set_variable"  # Store value in variable context
    INCREMENT = "increment"  # Increment a numeric variable
    BREAK_LOOP = "break_loop"  # Exit current loop early
    CONTINUE_LOOP = "continue_loop"  # Skip to next iteration


class FlowStep(BaseModel):
    """Single step in a sensor collection flow"""

    step_type: str = Field(..., description="Type of step to execute")

    # App launching
    package: Optional[str] = Field(None, description="Package name for launch_app")

    # Wait/delay
    duration: Optional[int] = Field(
        None, description="Duration in milliseconds for wait step"
    )

    # Tap
    x: Optional[int] = Field(None, description="X coordinate for tap")
    y: Optional[int] = Field(None, description="Y coordinate for tap")
    element: Optional[Dict[str, Any]] = Field(
        None,
        description="Element metadata for tap actions (text, content_desc, "
        "content_desc_pattern, resource_id, class, bounds)",
    )
    strict: bool = Field(
        False,
        description="Tap only if exactly one element matches, checked again right "
        "before the tap, and never fall back to coordinates (#27)",
    )

    # Swipe
    start_x: Optional[int] = None
    start_y: Optional[int] = None
    end_x: Optional[int] = None
    end_y: Optional[int] = None

    # Text input
    text: Optional[str] = Field(None, description="Text to type")

    # Keyevent
    keycode: Optional[str] = Field(None, description="Android keycode")

    # Action execution
    action_id: Optional[str] = Field(None, description="Action ID to execute")

    # Sensor capture
    sensor_ids: Optional[List[str]] = Field(
        None, description="List of sensor IDs to capture at this step"
    )

    # Screen validation
    validation_element: Optional[Dict[str, Any]] = Field(
        None, description="Element to verify presence"
    )
    validation_elements: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="Several elements that must ALL be present in the same UI dump",
    )

    # Conditional
    condition: Optional[str] = Field(
        None, description="Condition to evaluate (if/else)"
    )
    true_steps: Optional[List["FlowStep"]] = Field(
        None, description="Steps if condition is true"
    )
    false_steps: Optional[List["FlowStep"]] = Field(
        None, description="Steps if condition is false"
    )

    # Loop (Phase 9)
    iterations: Optional[int] = Field(
        None, ge=1, le=100, description="Number of times to repeat loop_steps"
    )
    loop_steps: Optional[List["FlowStep"]] = Field(
        None, description="Steps to repeat in loop"
    )
    loop_variable: Optional[str] = Field(
        None, description="Variable name for loop counter (0-indexed)"
    )

    # Variables (Phase 9)
    variable_name: Optional[str] = Field(
        None, description="Variable name for set_variable/increment"
    )
    variable_value: Optional[str] = Field(
        None, description="Value to set (can include ${var} references)"
    )
    increment_by: Optional[int] = Field(
        1, description="Amount to increment variable by"
    )

    # Comparing readings (#27, see utils/reading_check.py)
    compare_sensor_ids: Optional[List[str]] = Field(
        None, description="Sensors that must show the same number in this run"
    )
    dependent_sensor_ids: Optional[List[str]] = Field(
        None, description="Sensors to publish only if the compared ones agree"
    )
    compare_tolerance: float = Field(
        0,
        ge=0,
        allow_inf_nan=False,
        description="Allowed difference, for percentages in percentage points",
    )
    reread_steps: Optional[List["FlowStep"]] = Field(
        None, description="Steps that read the compared sensors once more"
    )

    # Retry logic
    retry_on_failure: bool = Field(False, description="Retry this step if it fails")
    max_retries: int = Field(3, ge=1, le=10, description="Max retry attempts")

    # Description for UI
    description: Optional[str] = Field(
        None, description="Human-readable description of this step"
    )

    # State validation (Phase 8 - Hybrid: XML + Screenshot + Activity)
    expected_ui_elements: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="Expected UI elements (text, class, resource-id) for state validation",
    )
    expected_activity: Optional[str] = Field(
        None, description="Expected Android activity name for state validation"
    )
    expected_screenshot: Optional[str] = Field(
        None, description="Base64 encoded screenshot (fallback validation)"
    )
    state_match_threshold: float = Field(
        0.80,
        ge=0.0,
        le=1.0,
        description="Similarity threshold for state matching (0.0-1.0)",
    )
    validate_state: bool = Field(
        True, description="Whether to validate state before executing this step"
    )
    recovery_action: str = Field(
        "force_restart_app",
        description="Recovery action on state mismatch: force_restart_app, skip_step, fail",
    )
    ui_elements_required: int = Field(
        1, ge=1, description="Minimum number of expected UI elements that must match"
    )

    # Screen awareness (Phase 1 - Activity Tracking)
    screen_activity: Optional[str] = Field(
        None, description="Activity when step was recorded (e.g., 'MainActivity')"
    )
    screen_package: Optional[str] = Field(
        None, description="Package when step was recorded (e.g., 'com.example.app')"
    )

    # Navigation (Phase 9 - Navigation Learning)
    expected_screen_id: Optional[str] = Field(
        None, description="Screen ID this step should start on (from navigation graph)"
    )
    target_screen_id: Optional[str] = Field(
        None,
        description="Screen a strict tap or go_back must open (from navigation "
        "graph). The step then also needs to start on expected_screen_id, and the "
        "flow stops if either is wrong",
    )
    navigation_required: bool = Field(
        False, description="If true, navigate to expected_screen_id before executing"
    )

    # Timestamp validation for refresh actions (ensure data actually updated)
    validate_timestamp: bool = Field(
        False, description="Validate timestamp element changed after refresh"
    )
    timestamp_element: Optional[Dict[str, Any]] = Field(
        None,
        description="Element containing 'last updated' timestamp (bounds, text, resource-id)",
    )
    refresh_max_retries: int = Field(
        3, ge=1, le=10, description="Max refresh attempts if timestamp unchanged"
    )
    refresh_retry_delay: int = Field(
        2000, ge=500, le=10000, description="Delay in ms between refresh retries"
    )

    @model_validator(mode="after")
    def _check_element_matching(self):
        """Refuse a bad pattern or strict tap when saving, not in the car (#27)."""
        if self.strict:
            element_matcher.check_strict(self.element)
        if self.step_type == reading_check.STEP_TYPE:
            reading_check.check_step(self)
        if self.target_screen_id:
            if not (self.expected_screen_id and self.screen_package):
                raise ValueError(
                    "target_screen_id needs expected_screen_id and screen_package"
                )
            if not (self.step_type == "go_back" or self.strict):
                raise ValueError("target_screen_id needs a strict tap or go_back")
        for spec in (
            self.element,
            self.validation_element,
            *(self.validation_elements or []),
            element_matcher.condition_spec(self.condition),
        ):
            element_matcher.check_pattern(
                element_matcher.get(spec, "content_desc_pattern")
            )
        return self


# Fields of a flow that change when it runs, not when someone edits it
RUN_STATE_FIELDS = (
    "last_executed",
    "last_success",
    "last_error",
    "execution_count",
    "success_count",
    "failure_count",
)


class SensorCollectionFlow(BaseModel):
    """
    Advanced flow for collecting multiple sensors efficiently
    One flow can navigate through multiple screens and capture many sensors
    """

    # Identity
    flow_id: str = Field(..., description="Unique flow ID (generated)")
    device_id: str = Field(..., description="Device this flow belongs to")
    stable_device_id: Optional[str] = Field(
        None, description="Stable device identifier (hashed Android ID)"
    )

    # Basic Configuration
    name: str = Field(..., min_length=1, max_length=100, description="Flow name")
    description: Optional[str] = Field(None, description="Flow description")

    # Flow Steps
    steps: List[FlowStep] = Field(..., description="Ordered list of steps to execute")

    # Update Configuration
    update_interval_seconds: int = Field(
        default=60, ge=5, le=3600, description="How often to run this flow"
    )
    enabled: bool = Field(True, description="Enable/disable this flow")

    # Error Handling
    stop_on_error: bool = Field(False, description="Stop flow if any step fails")
    max_flow_retries: int = Field(
        3, ge=1, le=10, description="Retry entire flow on failure"
    )
    flow_timeout: int = Field(
        60, ge=10, le=300, description="Max seconds for entire flow"
    )

    # Execution Start
    start_from_current_screen: bool = Field(
        False, description="If true, skip app restart and begin from current screen"
    )

    # Execution Method (Phase 1 - Execution Routing)
    execution_method: Literal["server", "android", "auto"] = Field(
        default="server",
        description="Where to execute this flow: server (ADB), android (companion app), or auto (smart routing)",
    )
    preferred_executor: str = Field(
        default="android", description="Preferred executor when using auto mode"
    )
    fallback_executor: str = Field(
        default="server", description="Fallback executor if preferred fails"
    )

    # Headless Mode (Screen Power Control)
    auto_wake_before: bool = Field(
        True, description="Auto-wake screen before flow execution"
    )
    auto_sleep_after: bool = Field(
        True, description="Auto-sleep screen after flow completion"
    )
    verify_screen_on: bool = Field(
        True, description="Fail flow if screen fails to wake"
    )
    wake_timeout_ms: int = Field(
        3000, ge=1000, le=10000, description="Max time to wait for screen wake"
    )

    # Backtrack (Return to Start) - For faster subsequent runs
    backtrack_after: bool = Field(
        True,
        description="Navigate back to starting screen after flow completes (enables faster next run)",
    )
    backtrack_to_app_home: bool = Field(
        False,
        description="If true, backtrack to app home instead of first capture screen",
    )

    # Metadata
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    target_app: Optional[str] = Field(None, description="Target app package name")
    auto_generated: bool = Field(False, description="True if flow was auto-generated")
    optimization_source: Optional[List[str]] = Field(
        None, description="IDs of source flows if this was created by optimization"
    )

    # Runtime State
    last_executed: Optional[datetime] = None
    last_success: Optional[bool] = None
    last_error: Optional[str] = None
    execution_count: int = 0
    success_count: int = 0
    failure_count: int = 0

    @model_validator(mode="after")
    def _check_comparisons(self):
        reading_check.check_flow(self.steps)
        return self

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "flow_id": "spotify_collection_001",
                "device_id": "192.168.1.100:5555",
                "name": "Spotify Multi-Sensor Collection",
                "description": "Collect Now Playing, Artist, and Volume from Spotify",
                "steps": [
                    {
                        "step_type": "launch_app",
                        "package": "com.spotify.music",
                        "description": "Launch Spotify",
                    },
                    {
                        "step_type": "wait",
                        "duration": 2000,
                        "description": "Wait for app to load",
                    },
                    {
                        "step_type": "validate_screen",
                        "validation_element": {
                            "text": "Now Playing",
                            "class": "android.widget.TextView",
                        },
                        "retry_on_failure": True,
                        "max_retries": 3,
                        "description": "Verify Now Playing screen",
                    },
                    {
                        "step_type": "capture_sensors",
                        "sensor_ids": ["spotify_song", "spotify_artist"],
                        "description": "Capture song and artist from Now Playing screen",
                    },
                    {
                        "step_type": "execute_action",
                        "action_id": "spotify_goto_settings",
                        "description": "Navigate to settings",
                    },
                    {"step_type": "wait", "duration": 1000},
                    {
                        "step_type": "capture_sensors",
                        "sensor_ids": ["spotify_volume"],
                        "description": "Capture volume from settings",
                    },
                    {"step_type": "go_home", "description": "Return to home screen"},
                ],
                "update_interval_seconds": 60,
                "enabled": True,
                "stop_on_error": False,
                "max_flow_retries": 3,
                "flow_timeout": 60,
            }
        }
    )


class StepResult(BaseModel):
    """Result of executing a single step"""

    step_index: int
    step_type: str
    description: Optional[str] = None
    success: bool
    error_message: Optional[str] = None
    # For capture_sensors: {sensor_id: {name: str, value: any}}
    # For execute_action: {action_id: str, action_name: str, result: str}
    details: Dict[str, Any] = {}


class FlowExecutionResult(BaseModel):
    """Result of executing a flow"""

    flow_id: str
    success: bool
    executed_steps: int
    failed_step: Optional[int] = None
    error_message: Optional[str] = None
    error_hint: Optional[str] = None  # User-friendly troubleshooting hint
    captured_sensors: Dict[str, Any] = {}  # sensor_id -> value
    # Internal (#27): a step that sent a strict tap must not be retried
    strict_taps_sent: int = Field(0, exclude=True)
    captured_screenshots: List[Dict[str, Any]] = []  # Screenshots captured during flow
    step_results: List[StepResult] = []  # Per-step results with values
    learned_screens: List[Dict[str, Any]] = (
        []
    )  # Screens learned during Learn Mode execution
    execution_time_ms: int
    timestamp: datetime = Field(default_factory=datetime.now)
    # Internal (#26): age labels read in this run
    age_labels: Optional[Any] = Field(None, exclude=True)
    # Internal (#26): sensors this run tried to read, also if saving that failed
    tried_sensors: Set[str] = Field(default_factory=set, exclude=True)
    # Internal (#27): how often this run's flows read each sensor
    intervals: Optional[Any] = Field(None, exclude=True)
    # Internal (#27): sensors left out because their interval was not over
    not_due: List[str] = Field(default_factory=list, exclude=True)
    # Internal (#27): and the others that a capture step came to
    due: List[str] = Field(default_factory=list, exclude=True)
    # Internal (#27): readings held back until others agree
    reading_check: Optional[Any] = Field(None, exclude=True)
    # Internal (#27): inside reread_steps, where the app must not be restarted
    reading_again: bool = Field(False, exclude=True)
    # Internal (#27): the apps this run read from. A second reading stays in them
    apps_read: Set[str] = Field(default_factory=set, exclude=True)
    # Internal (#27): the phone may be on any screen, so run no more steps
    stop_flow: bool = Field(False, exclude=True)
    # Internal: the last launch_app did not reach its screen, so stop the flow
    launch_failed: bool = Field(False, exclude=True)

    # Enhanced tracking (v0.4.0-beta.3.21)
    navigation_failures: List[Dict[str, Any]] = []  # Steps where navigation failed
    bounds_repaired: List[Dict[str, Any]] = []  # Elements with auto-repaired bounds
    partial_success: bool = False  # True if some steps succeeded but flow had issues

    # Set by the scheduler's auto mode
    execution_method: str = "server"
    used_fallback: bool = False

    # Execution mode flags (set by caller, used by step executors)
    strict_mode: bool = False  # Fail on navigation errors
    repair_mode: bool = False  # Auto-update drifted bounds
    force_execute: bool = False  # Bypass sensor-due-check

    @property
    def nothing_due(self) -> bool:
        """No sensor the run came to was due, so it read nothing (#27)."""
        return self.success and bool(self.not_due) and not self.due


class FlowList(BaseModel):
    """List of flows for a device"""

    device_id: str
    flows: List[SensorCollectionFlow] = []
    version: str = "0.0.40"
    last_modified: datetime = Field(default_factory=datetime.now)


def last_run(flow: SensorCollectionFlow) -> Tuple[float, int]:
    """Sort key to find the most recently used copy of a flow"""
    executed = flow.last_executed
    return executed.timestamp() if executed else 0.0, flow.execution_count


# Simple mode: Auto-generate flow from sensor navigation config
def sensor_to_simple_flow(sensor) -> SensorCollectionFlow:
    """
    Convert a sensor with navigation config to a simple single-sensor flow
    This allows backward compatibility with simple mode
    """
    steps = []

    # Step 1: Launch app if specified
    if sensor.target_app:
        steps.append(
            FlowStep(
                step_type=FlowStepType.LAUNCH_APP,
                package=sensor.target_app,
                description=f"Launch {sensor.target_app}",
            )
        )

        # Wait for app to load
        steps.append(
            FlowStep(
                step_type=FlowStepType.WAIT,
                duration=2000,
                description="Wait for app to load",
            )
        )

    # Step 2: Execute prerequisite actions
    for action_id in sensor.prerequisite_actions:
        steps.append(
            FlowStep(
                step_type=FlowStepType.EXECUTE_ACTION,
                action_id=action_id,
                description=f"Execute action {action_id}",
            )
        )

        # Brief wait between actions
        steps.append(FlowStep(step_type=FlowStepType.WAIT, duration=500))

    # Step 3: Execute navigation sequence if specified
    if sensor.navigation_sequence:
        for nav_step in sensor.navigation_sequence:
            steps.append(FlowStep(**nav_step))

    # Step 4: Validate screen if specified
    if sensor.validation_element:
        steps.append(
            FlowStep(
                step_type=FlowStepType.VALIDATE_SCREEN,
                validation_element=sensor.validation_element,
                retry_on_failure=True,
                max_retries=sensor.max_navigation_attempts,
                description="Validate correct screen",
            )
        )

    # Step 5: Capture this sensor
    steps.append(
        FlowStep(
            step_type=FlowStepType.CAPTURE_SENSORS,
            sensor_ids=[sensor.sensor_id],
            description=f"Capture {sensor.friendly_name}",
        )
    )

    # Step 6: Go home if specified
    if sensor.return_home_after:
        steps.append(
            FlowStep(
                step_type=FlowStepType.GO_HOME, description="Return to home screen"
            )
        )

    # Create flow
    return SensorCollectionFlow(
        flow_id=f"simple_{sensor.sensor_id}",
        device_id=sensor.device_id,
        name=f"Simple Flow: {sensor.friendly_name}",
        description=f"Auto-generated simple flow for sensor {sensor.friendly_name}",
        steps=steps,
        update_interval_seconds=sensor.update_interval_seconds,
        enabled=sensor.enabled,
        flow_timeout=sensor.navigation_timeout,
    )
