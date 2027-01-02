"""
Age labels read during one flow run, for sensors that link to one (#26).

Some apps show the age only at the top of a page, or not on the detail page at
all. SensorDefinition.source_time_sensor names the sensor that reads the label
(its source_time_pattern). The linked sensor then gets the source_time and text
of that sensor, but only if

- that sensor was read earlier in the same run, or in the same snapshot
- its last read in this run worked, and its label was clear
- both were on the same device and in the same app

Otherwise the time is unknown. The time stays the one from when the label was on
the screen. If the app loads new data in between, the value is newer than its
source_time says, never older.

A label sensor that a compare_sensors step holds back is not known until that step.
A sensor that links to it must then be in the same step's dependent_sensor_ids.

Two cars in one app can't be told apart. Linking the right sensors is up to whoever
sets it up.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from . import freshness, source_time


def uses_link(sensor) -> bool:
    """False for None and for sensors that do not link to another one."""
    return freshness.is_tracked(sensor) and bool(
        getattr(sensor, "source_time_sensor", None)
    )


def app_of(ui_elements: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """The app a dump shows. None if it is not clear."""
    apps = {e["package"] for e in ui_elements or [] if e.get("package")}
    return apps.pop() if len(apps) == 1 else None


def _same_device(a, b) -> bool:
    if a.device_id == b.device_id:
        return True
    return bool(a.stable_device_id) and a.stable_device_id == b.stable_device_id


@dataclass
class _Label:
    sensor: Any
    app: Optional[str]
    observed_at: datetime
    source_time: Optional[datetime]
    text: Optional[str]


class AgeLabels:
    """needed: sensors to read in this run even if they are not due, because a
    sensor that is due links to them."""

    def __init__(self, needed: Iterable[str] = ()):
        self.needed = set(needed)
        self._labels: Dict[str, _Label] = {}

    def note(self, sensor, ui_elements, observed_at: datetime) -> None:
        """Call after source_time.record_from_label() for a successful read."""
        if not source_time.uses_label(sensor):
            return
        self._labels[sensor.sensor_id] = _Label(
            sensor,
            app_of(ui_elements),
            observed_at,
            freshness.known_source_time(sensor),
            sensor.freshness.source_text,
        )

    def forget(self, sensor_id: str) -> None:
        """The last read failed, so an earlier label no longer counts."""
        self._labels.pop(sensor_id, None)

    def record(self, sensor, ui_elements, observed_at: datetime) -> None:
        """Set source_time of a linked sensor after a successful read."""
        if not uses_link(sensor):
            return
        label = self._labels.get(sensor.source_time_sensor)
        if (
            label is None
            or label.observed_at > observed_at
            or label.app is None
            or label.app != app_of(ui_elements)
            or not _same_device(label.sensor, sensor)
        ):
            freshness.record_source(sensor, None, None)
        else:
            freshness.record_source(sensor, label.source_time, label.text)
