"""
What a sensor value looks like on its MQTT state topic.

Shared by the MQTT publishers and by freshness.confirmed_value (#26), which has
to equal the published state for consumers to compare the two.
"""

from typing import Any


def to_state_payload(sensor, value: Any) -> Any:
    """Binary sensors publish ON/OFF; every other value is published as is."""
    if getattr(sensor, "sensor_type", None) != "binary_sensor":
        return value
    text = "" if value is None else str(value)
    if text in ("", "None", "null") or text.lower() in ("0", "false", "off", "no"):
        return "OFF"
    return "ON"
