"""Wording of app age labels (issue #26): certain ages parse, the rest is unknown."""

import importlib.util
import time
from datetime import timedelta
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[1] / "backend" / "utils" / "relative_age.py"
_spec = importlib.util.spec_from_file_location("_relative_age", _path)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
parse_age = _module.parse_age

MIN, HOUR, DAY = 60, 3600, 86400


@pytest.mark.parametrize(
    "text, youngest, oldest",
    [
        ("Letzte Aktualisierung: vor 4 Minuten", 4 * MIN, 5 * MIN),
        ("vor einer Minute", MIN, 2 * MIN),
        ("vor 1 Stunde", HOUR, 2 * HOUR),
        ("vor 1 Stunde und 5 Minuten", 65 * MIN, 66 * MIN),
        ("vor\u00a02 Std. 3 Min.", 123 * MIN, 124 * MIN),
        ("vor 2 Tagen", 2 * DAY, 3 * DAY),
        ("Letzte Aktualisierung: jetzt", 0, MIN),
        ("Soeben aktualisiert", 0, MIN),
        ("Fahrzeuginformationen wurden gerade eben aktualisiert", 0, MIN),
        ("1 hr 5 min ago", 65 * MIN, 66 * MIN),
        ("Updated 5 minutes ago", 5 * MIN, 6 * MIN),
        ("Last updated: an hour ago", HOUR, 2 * HOUR),
        ("Updated just now", 0, MIN),
        ("1 hour and 5 minutes ago", 65 * MIN, 66 * MIN),
        ("1h5m ago", 65 * MIN, 66 * MIN),
    ],
)
def test_age_window(text, youngest, oldest):
    window = parse_age(text)
    assert window == (timedelta(seconds=youngest), timedelta(seconds=oldest))


@pytest.mark.parametrize(
    "text",
    [
        None, "", "--", "10:04", "gestern", "vor 3 Monaten", "in 5 minutes",
        "Jetzt aktualisieren", "Update now",  # buttons
        "vor etwa 5 Minuten", "about 5 minutes ago", "Updated over 2 hours ago",
        "1.5 hours ago", "vor 1,5 Stunden", "1:30 hours ago",
        "1 month, 3 days ago", "1 month 3 days ago",
        "vor 12345 Minuten", "vor 4 Minuten, vor 9 Minuten",
        # other text changes the meaning
        "Letzte Aktualisierung: vor 3 Monaten, geprüft vor 5 Minuten",
        "Updated: 3 months ago | Checked: 5 minutes ago",
        "Letzte Aktualisierung: noch nie. Soeben verbunden",
        "Updated yesterday (5 minutes ago)", "1 hour, few seconds ago",
        "1h:30m ago", "3-5 minutes ago", "3M ago",
        "ca. vor 5 Minuten", "vor 5 Minuten oder mehr", "vor 30 Minuten+",
        "vor 5 Minuten bis 2 Stunden", "More than: 5 minutes ago",
        # refresh running or failed
        "Fahrzeugdaten werden soeben aktualisiert", "Aktualisieren: jetzt",
        "Update: now", "Update failed: 4 minutes ago",
        "Letzte Aktualisierung vor 4 Minuten fehlgeschlagen",
    ],
)
def test_uncertain_wording_is_unknown(text):
    assert parse_age(text) is None


def test_long_input_is_fast():
    start = time.perf_counter()
    assert parse_age("updated " + "1 s " * 200 + "x") is None
    assert time.perf_counter() - start < 1
