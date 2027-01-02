"""
Which sensors a flow run reads (#27).

A flow repeats from the start of its last run, but a sensor's interval counts from
its last reading, some seconds into that run. With the same interval for both, the
next run came those few seconds too early and skipped the sensor, so it was only
read every second time.

So a run compares its own start with the start of the run that read the sensor
last. Starts vary a little, for example when flows wait for each other. A run
therefore also reads a sensor that is due within almost half the flow's interval,
because the next run would be further off. A sensor that is slower than its flow
still skips the runs in between.
"""

from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Tuple

from utils import reading_check

# Below a half: with 1.5 times the flow's interval both runs are equally far off,
# and the later one is meant
EARLY = 0.45

# (device, sensor) -> (last_updated, start of the run that read it). Only in
# memory: after a restart the time of the reading itself is used once.
_run_starts: Dict[Tuple[str, str], Tuple[datetime, datetime]] = {}


def _naive_utc(value) -> Optional[datetime]:
    """last_updated in one form, or None if it is missing or unreadable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value and value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value or None


def seconds_until_due(sensor) -> float:
    """From the last reading alone. 0 if it is due."""
    last_updated = _naive_utc(sensor.last_updated) if sensor else None
    if not last_updated:
        return 0
    elapsed = (datetime.utcnow() - last_updated).total_seconds()
    return max(0, sensor.update_interval_seconds - elapsed)


class RunIntervals:
    """One run: when it started and how often its flows read each sensor."""

    def __init__(self, flows: Iterable = ()):
        self.start = datetime.utcnow()
        self._flow_seconds: Dict[str, float] = {}
        for flow in flows:
            every = flow.update_interval_seconds
            for sensor_id in reading_check.captured_ids(flow.steps):
                known = self._flow_seconds.get(sensor_id, every)
                self._flow_seconds[sensor_id] = min(known, every)

    def is_due(self, sensor_id: str, sensor) -> bool:
        """The same answer during the whole run."""
        last_updated = _naive_utc(sensor.last_updated) if sensor else None
        if not last_updated:
            return True
        read_at, last_start = _run_starts.get(
            (sensor.device_id, sensor.sensor_id), (None, None)
        )
        if read_at != last_updated:  # Read by something else, or before a restart
            last_start = last_updated
        every = sensor.update_interval_seconds
        early = min(self._flow_seconds.get(sensor_id, 0), every) * EARLY
        return (self.start - last_start).total_seconds() >= every - early

    def note_reading(self, sensor) -> None:
        """Call after last_updated is set."""
        read_at = _naive_utc(sensor.last_updated)
        _run_starts[(sensor.device_id, sensor.sensor_id)] = (read_at, self.start)
