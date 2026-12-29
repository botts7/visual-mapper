"""
Sensor freshness metadata (issue #26).

Opt-in per sensor (SensorDefinition.track_freshness). Keeps three times apart:

- last_attempt: when we last tried to read the sensor (success or not)
- last_success: when a read last produced a usable value. A successful read of
  an unchanged value still moves it forward.
- source_time:  when the source itself says the value was measured. None means
  unknown; it is never derived from the read time alone. It comes from an age
  label in the app (source_time_pattern, see source_time.py), from the label of
  another sensor (source_time_sensor, see age_labels.py) or from a reader
  that passes it to record_success(). source_text is the label as shown.

On a failed read the last good value and its timestamps stay as they are; only
last_attempt, capture_status, failure_reason and consecutive_failures change.
A sensor that a run should have read but never got to (the flow stopped, or its
page did not open) is marked failed with "not_reached". last_attempt stays: there
was no attempt. Only sensors of capture steps at the top level of the flow count,
as a condition or loop may leave its steps out on purpose.
A configured fallback_value is a failed read too: for opted-in sensors it is not
published, so a real 0 and a fallback 0 can be told apart.

confirmed_value is the state payload of the last successful read. HA receives
state and attributes on separate topics, so a consumer can trust a reading only
once the state equals confirmed_value. If the state publish was lost (broker
down), the two differ until the next successful read, so the consumer holds.
It is the MQTT payload: HA shows binary ON/OFF as on/off, and a unit conversion
set in HA (km to mi) makes the shown state differ from it.

Scheduling does not use any of this; it keeps using sensor.last_updated.
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import BaseModel

from .state_payload import to_state_payload

CAPTURE_OK = "ok"
CAPTURE_FAILED = "failed"

# Short, stable reasons. Callers may pass others; keep them short.
REASON_NOT_FOUND = "element_not_found"
REASON_EMPTY = "empty_value"
REASON_EXTRACTION_ERROR = "extraction_error"
REASON_CAPTURE_ERROR = "capture_error"
REASON_FALLBACK = "fallback_used"  # only the fallback_value was available
REASON_NOT_REACHED = "not_reached"  # the run ended without trying to read it

MAX_REASON_LENGTH = 120
MAX_SOURCE_TEXT_LENGTH = 200


class SensorFreshness(BaseModel):
    """Persisted with the sensor so a restart cannot make old data look new."""

    last_attempt: Optional[datetime] = None
    last_success: Optional[datetime] = None
    source_time: Optional[datetime] = None
    source_text: Optional[str] = None  # app label source_time was read from
    confirmed_value: Optional[str] = None  # state payload of last_success
    capture_status: Optional[str] = None  # "ok" | "failed" | None (never tried)
    failure_reason: Optional[str] = None
    consecutive_failures: int = 0


def utcnow() -> datetime:
    """Single clock for freshness and last_updated (patched in tests)."""
    return datetime.now(timezone.utc)


def is_tracked(sensor) -> bool:
    return bool(getattr(sensor, "track_freshness", False))


def _state(sensor) -> SensorFreshness:
    state = getattr(sensor, "freshness", None)
    if state is None:
        state = SensorFreshness()
        sensor.freshness = state
    return state


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def record_success(
    sensor,
    now: Optional[datetime] = None,
    source_time: Optional[datetime] = None,
    value: Any = None,
) -> bool:
    """
    Record a usable read. source_time is optional evidence from the source;
    without it the stored source_time is left as it was. value is what was read;
    without it confirmed_value is left as it was.

    Returns False (and does nothing) for sensors that have not opted in.
    """
    if not is_tracked(sensor):
        return False
    now = now or utcnow()
    state = _state(sensor)
    state.last_attempt = now
    state.last_success = now
    if source_time is not None:
        state.source_time = _as_utc(source_time)
    if value is not None:
        state.confirmed_value = str(to_state_payload(sensor, value))
    state.capture_status = CAPTURE_OK
    state.failure_reason = None
    state.consecutive_failures = 0
    return True


def known_source_time(sensor) -> Optional[datetime]:
    state = getattr(sensor, "freshness", None)
    return _as_utc(state.source_time) if state and state.source_time else None


def record_source(
    sensor, source_time: Optional[datetime], source_text: Optional[str]
) -> None:
    """Replace the source evidence of a successful read; None clears it."""
    if not is_tracked(sensor):
        return
    state = _state(sensor)
    state.source_time = _as_utc(source_time) if source_time else None
    state.source_text = source_text[:MAX_SOURCE_TEXT_LENGTH] if source_text else None


def record_failure(sensor, reason: str, now: Optional[datetime] = None) -> bool:
    """
    Record a failed read. The value, last_success and source_time are kept.

    Returns False (and does nothing) for sensors that have not opted in.
    """
    if not is_tracked(sensor):
        return False
    state = _state(sensor)
    state.last_attempt = now or utcnow()
    _mark_failed(state, reason)
    return True


def record_not_reached(sensor) -> bool:
    """Like record_failure(), for a sensor the run never tried to read."""
    if not is_tracked(sensor):
        return False
    _mark_failed(_state(sensor), REASON_NOT_REACHED)
    return True


def _mark_failed(state: SensorFreshness, reason: str) -> None:
    state.capture_status = CAPTURE_FAILED
    state.failure_reason = (reason or "unknown")[:MAX_REASON_LENGTH]
    state.consecutive_failures += 1


def last_attempt(sensor) -> Optional[datetime]:
    state = getattr(sensor, "freshness", None)
    return state.last_attempt if state else None


def _iso(value: Optional[datetime]) -> Optional[str]:
    return _as_utc(value).isoformat() if value else None


def freshness_attributes(sensor) -> Dict[str, Any]:
    """MQTT attribute keys for an opted-in sensor; {} otherwise."""
    if not is_tracked(sensor):
        return {}
    state = getattr(sensor, "freshness", None) or SensorFreshness()
    return {
        "last_attempt": _iso(state.last_attempt),
        "last_success": _iso(state.last_success),
        "source_time": _iso(state.source_time),
        "source_text": state.source_text,
        "confirmed_value": state.confirmed_value,
        "capture_status": state.capture_status,
        "failure_reason": state.failure_reason,
        "consecutive_failures": state.consecutive_failures,
    }


# Freshness fields the editor may leave out; a plain replace would drop them.
# current_value / last_updated are deliberately not carried over: an edit
# (e.g. a new extraction rule) still forces a fresh capture, as before.
STATE_FIELDS = (
    "freshness",
    "track_freshness",
    "source_time_pattern",
    "source_time_sensor",
)


def _label_source(sensor) -> tuple:
    """Where the age label comes from. Only one of the two is set."""
    return (
        getattr(sensor, "source_time_pattern", None),
        getattr(sensor, "source_time_sensor", None),
    )


def carry_over_state(incoming, existing) -> None:
    """Copy capture-owned fields from the stored sensor when the update request
    did not send them. Fields the request did send win."""
    if existing is None:
        return
    sent = getattr(incoming, "model_fields_set", set())
    has_new_source = any(_label_source(incoming))
    for field in STATE_FIELDS:
        if field.startswith("source_time_") and has_new_source:
            continue  # It replaces the stored one of either kind
        if field not in sent:
            setattr(incoming, field, getattr(existing, field, None))

    # Another label (or none): the old one no longer says when this was measured
    before = _label_source(existing)
    if any(before) and before != _label_source(incoming):
        if getattr(incoming, "freshness", None):
            incoming.freshness = incoming.freshness.model_copy(
                update={"source_time": None, "source_text": None}
            )
