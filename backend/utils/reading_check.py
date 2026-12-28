"""
Publish a reading only if two others agree (issue #27).

Some apps show the same value on two screens. If the overview says 68 % and the
detail page 67 %, one of them is old, and whatever else the detail page says may
be old too. A compare_sensors step names the readings that must agree and the
ones that depend on it:

    {"step_type": "compare_sensors",
     "compare_sensor_ids": ["overview_soc", "detail_soc"],
     "dependent_sensor_ids": ["charging_error"],
     "compare_tolerance": 0,
     "reread_steps": [...]}

- Values are compared as numbers, so 68 matches 68.0. The tolerance is absolute,
  so for percentages it is in percentage points.
- Only values read in this run count, and never a fallback value.
- Dependent readings are held back until the step has run. If the readings do not
  agree, or the step is never reached, they count as failed reads: the last good
  value stays. All other readings are published as usual.
- Another flow that reads a dependent sensor still publishes it.
- reread_steps go back to both screens and read them once more, only if the
  values differ. They must read the dependent sensors again too.
  Steps that act on something, restart the app or ask it for new data are refused,
  but a tap or swipe can still do that in some apps, so choose them with care.
"""

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

STEP_TYPE = "compare_sensors"

REASON_DISAGREE = "readings_disagree"
REASON_INCOMPLETE = "comparison_incomplete"  # A reading is missing or no number
REASON_NOT_COMPARED = "not_compared"  # The step was not reached

# What reread_steps may do: move between screens and read
_REREAD_TYPES = {
    "wait",
    "tap",
    "swipe",
    "go_back",
    "capture_sensors",
}


def find_comparisons(steps: Optional[Iterable]) -> Iterator:
    """compare_sensors steps, also inside conditionals and loops."""
    for step in steps or []:
        if getattr(step, "step_type", None) == STEP_TYPE:
            yield step
        for name in ("true_steps", "false_steps", "loop_steps"):
            yield from find_comparisons(getattr(step, name, None))


def _captured_ids(steps: Optional[Iterable]) -> Set[str]:
    ids: Set[str] = set()
    for step in steps or []:
        if step.step_type == "capture_sensors":
            ids.update(step.sensor_ids or [])
        for name in ("true_steps", "false_steps", "loop_steps"):
            ids |= _captured_ids(getattr(step, name, None))
    return ids


def contains_comparison(steps: Optional[Iterable]) -> bool:
    return any(True for _ in find_comparisons(steps))


# ---------- checks when saving ----------


def check_step(step) -> None:
    compared = step.compare_sensor_ids or []
    if len(set(compared)) < 2:
        raise ValueError("compare_sensors needs two different compare_sensor_ids")
    if not step.dependent_sensor_ids:
        raise ValueError("compare_sensors needs dependent_sensor_ids to hold back")
    if step.retry_on_failure:
        raise ValueError("compare_sensors can't be retried, use reread_steps")
    if not step.reread_steps:
        return
    for nested in step.reread_steps:
        if nested.step_type not in _REREAD_TYPES:
            raise ValueError(f"reread_steps can't contain {nested.step_type}")
        if nested.step_type == "tap" and not nested.strict:
            raise ValueError("a tap in reread_steps must be strict")
        if nested.validate_timestamp:
            raise ValueError("reread_steps can't wait for a refresh")
    read = {
        sensor_id
        for nested in step.reread_steps
        if nested.step_type == "capture_sensors"
        for sensor_id in nested.sensor_ids or []
    }
    needed = [*compared, *step.dependent_sensor_ids]
    missing = [sensor_id for sensor_id in needed if sensor_id not in read]
    if missing:
        raise ValueError(f"reread_steps must read {', '.join(missing)} again")


def _is_in_loop(steps: Optional[Iterable]) -> bool:
    return any(
        contains_comparison(step.loop_steps)
        or _is_in_loop(step.true_steps)
        or _is_in_loop(step.false_steps)
        for step in steps or []
    )


def check_flow(steps: Iterable) -> None:
    if _is_in_loop(steps):
        raise ValueError("compare_sensors runs once per flow, so not in a loop")
    seen: Set[str] = set()
    for step in find_comparisons(steps):
        dependents = set(step.dependent_sensor_ids or [])
        if dependents & seen:
            raise ValueError(
                "a sensor can depend on only one compare_sensors step: "
                + ", ".join(sorted(dependents & seen))
            )
        seen |= dependents


# ---------- running ----------


def as_number(value: Any) -> Optional[Decimal]:
    """The value as a number, or None. "68 %" counts, "68 km" does not."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip().removesuffix("%").strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


@dataclass
class Reading:
    """One read value with what is needed to publish it later."""

    sensor: Any
    value: Any
    capture_time: Any
    ui_elements: Any = None
    snapshot_time: Any = None


@dataclass
class ReadingCheck:
    """The comparisons of one flow run."""

    steps: List[Any]
    failures: int = 0
    message: str = ""
    captured_ids: Optional[Set[str]] = None  # Everything the flow reads
    _values: Dict[str, Any] = field(default_factory=dict)
    _held: Dict[str, Reading] = field(default_factory=dict)
    _verdicts: Dict[str, Optional[str]] = field(default_factory=dict)
    _missed: Set[str] = field(default_factory=set)

    @classmethod
    def for_steps(cls, steps) -> Optional["ReadingCheck"]:
        found = list(find_comparisons(steps))
        return cls(found, captured_ids=_captured_ids(steps)) if found else None

    def involves(self, sensor_id: str) -> bool:
        """These are read in every run, whatever their own update interval is."""
        return any(
            sensor_id in step.compare_sensor_ids
            or sensor_id in step.dependent_sensor_ids
            for step in self.steps
        )

    def note(self, sensor_id: str, value: Any) -> None:
        """A value that was really read in this run."""
        self._values[sensor_id] = value
        self._missed.discard(sensor_id)

    def note_failure(self, sensor_id: str) -> None:
        """The latest read failed, so an earlier one no longer counts."""
        self._values.pop(sensor_id, None)
        self._held.pop(sensor_id, None)
        self._missed.add(sensor_id)

    def is_missed(self, sensor_id: str) -> bool:
        return sensor_id in self._missed

    def _depends(self, sensor_id: str) -> bool:
        return any(sensor_id in step.dependent_sensor_ids for step in self.steps)

    def split(
        self, readings: List[Reading]
    ) -> Tuple[List[Reading], List[Tuple[Reading, str]]]:
        """(publish now, [(rejected, reason)]). The rest is held back."""
        publish, rejected = [], []
        for reading in readings:
            sensor_id = reading.sensor.sensor_id
            if not self._depends(sensor_id):
                publish.append(reading)
            elif sensor_id not in self._verdicts:
                self._held[sensor_id] = reading
            elif self._verdicts[sensor_id] is None:
                publish.append(reading)
            else:
                rejected.append((reading, self._verdicts[sensor_id]))
        return publish, rejected

    def compare(self, step) -> Tuple[Optional[str], str]:
        """(reason, message). The reason is None if the readings agree."""
        if self.captured_ids is not None:
            # Most likely a typo, and then the real sensor is not held back
            unread = {*step.compare_sensor_ids, *step.dependent_sensor_ids}
            unread -= self.captured_ids
            if unread:
                names = ", ".join(sorted(unread))
                return REASON_INCOMPLETE, f"No step of this flow reads {names}"
        numbers = {i: as_number(self._values.get(i)) for i in step.compare_sensor_ids}
        missing = [i for i, number in numbers.items() if number is None]
        if missing:
            return REASON_INCOMPLETE, f"No number was read for {', '.join(missing)}"
        spread = max(numbers.values()) - min(numbers.values())
        shown = ", ".join(f"{i} = {self._values[i]}" for i in numbers)
        if spread > Decimal(str(step.compare_tolerance)):
            return REASON_DISAGREE, f"Readings do not agree: {shown}"
        return None, f"Readings agree: {shown}"

    def start_reread(self, step) -> List[Reading]:
        """Forget what was read. Returns the readings that were held back."""
        for sensor_id in {*step.compare_sensor_ids, *step.dependent_sensor_ids}:
            self._values.pop(sensor_id, None)
            self._missed.discard(sensor_id)
        return self._take_held(step.dependent_sensor_ids)

    def is_decided(self, step) -> bool:
        return all(i in self._verdicts for i in step.dependent_sensor_ids)

    def agreed(self, step) -> bool:
        return all(self._verdicts.get(i) is None for i in step.dependent_sensor_ids)

    def decide(self, step, reason: Optional[str], message: str) -> List[Reading]:
        """Settle the step. Returns the readings that were held back for it."""
        self.message = message
        for sensor_id in step.dependent_sensor_ids:
            self._verdicts[sensor_id] = reason
        if reason:
            self.failures += 1
        return self._take_held(step.dependent_sensor_ids)

    def take_unchecked(self) -> List[Reading]:
        """Readings whose comparison never ran."""
        return self._take_held(list(self._held))

    def _take_held(self, sensor_ids) -> List[Reading]:
        return [self._held.pop(i) for i in sensor_ids if i in self._held]
