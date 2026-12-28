"""An awake phone must not be treated as showing a screensaver.

Runs the real ADBBridge methods against a fake device, no real device.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.adb.adb_bridge import ADBBridge  # noqa: E402

# Exact output of a Samsung S23 Ultra that is awake.
AWAKE_S23 = (
    "mWakefulness=Awake\n"
    "mWakefulnessChanging=false\n"
    "mKeepDreamingWhenUnplugging=false\n"
    "mWakefulness=1\n"
)
DREAMING_S23 = (
    "mWakefulness=Dreaming\n"
    "mWakefulnessChanging=false\n"
    "mKeepDreamingWhenUnplugging=false\n"
    "mWakefulness=2\n"
)
CLOCK_STOP = "am force-stop com.google.android.deskclock"
WAKEUP = "input keyevent 224"
AWAKEN = "service call dreams 2"
HOME = "input keyevent 3"
BACK = "input keyevent 4"


class FakeDevice:
    """Dreams until a command in `ended_by` is run."""

    def __init__(self, dreaming, ended_by=(), failing=(), awake=AWAKE_S23):
        self.dreaming = dreaming
        self.ended_by = ended_by
        self.failing = failing
        self.awake = awake
        self.actions = []

    async def shell(self, command):
        if command.startswith("dumpsys power"):
            return DREAMING_S23 if self.dreaming else self.awake
        if command.startswith(("dumpsys", "getprop")):
            return ""
        self.actions.append(command)
        if command in self.failing:
            raise RuntimeError("shell failed")
        if command in self.ended_by:
            self.dreaming = False
        return ""

    @property
    def force_stops(self):
        return [a for a in self.actions if "force-stop" in a]


def call(device, method):
    bridge = ADBBridge.__new__(ADBBridge)
    bridge._resolve_device_connection = AsyncMock(return_value=(device, "device"))
    with patch("asyncio.sleep", AsyncMock()):
        return asyncio.run(getattr(bridge, method)("device"))


@pytest.mark.parametrize(
    "awake",
    [
        AWAKE_S23,
        AWAKE_S23.replace("\n", "\r\n"),
        "mWakefulness=Awake\nmDreamingLockscreen=false\n",
        "mWakefulness=Asleep\nmKeepDreamingWhenUnplugging=true\n",
        "",
    ],
)
def test_dismiss_leaves_a_phone_without_screensaver_alone(awake):
    device = FakeDevice(dreaming=False, awake=awake)
    assert call(device, "dismiss_screensaver") is True
    assert device.actions == []


def test_launch_app_closes_the_shade_before_checking_for_a_lock_screen():
    device = FakeDevice(dreaming=False)
    bridge = ADBBridge.__new__(ADBBridge)
    bridge._resolve_device_connection = AsyncMock(return_value=(device, "device"))

    async def clean_ui_state(*_args):
        assert device.actions == ["cmd statusbar collapse"]
        return True

    bridge._ensure_clean_ui_state = clean_ui_state
    with patch("asyncio.sleep", AsyncMock()):
        assert asyncio.run(bridge.launch_app("device", "com.example")) is True
    assert device.force_stops == []
    assert HOME not in device.actions


def test_wake_screen_on_awake_phone_only_sends_wakeup():
    device = FakeDevice(dreaming=False)
    assert call(device, "wake_screen") is True
    assert device.actions == [WAKEUP]


@pytest.mark.parametrize("method", ["dismiss_screensaver", "wake_screen"])
@pytest.mark.parametrize("ended_by", [WAKEUP, AWAKEN, HOME])
def test_real_screensaver_ends_without_force_stop(method, ended_by):
    device = FakeDevice(dreaming=True, ended_by=[ended_by])
    assert call(device, method) is True
    assert device.dreaming is False
    assert device.force_stops == []


def test_wake_screen_stays_off_home_and_back_when_wakeup_is_enough():
    device = FakeDevice(dreaming=True, ended_by=[WAKEUP])
    call(device, "wake_screen")
    assert HOME not in device.actions
    assert BACK not in device.actions


def test_failed_command_moves_on_to_the_next_one():
    device = FakeDevice(dreaming=True, failing=[WAKEUP], ended_by=[AWAKEN])
    assert call(device, "dismiss_screensaver") is True
    assert device.force_stops == []


def test_clock_survives_when_another_screensaver_app_was_the_cause():
    device = FakeDevice(
        dreaming=True, ended_by=["am force-stop com.neilturner.aerialviews"]
    )
    assert call(device, "dismiss_screensaver") is True
    assert device.force_stops == ["am force-stop com.neilturner.aerialviews"]


def test_clock_is_force_stopped_only_as_the_last_resort():
    device = FakeDevice(dreaming=True, ended_by=[CLOCK_STOP])
    assert call(device, "dismiss_screensaver") is True
    assert device.force_stops[-1] == CLOCK_STOP
    assert device.actions.index(CLOCK_STOP) > device.actions.index(HOME)


def test_dismiss_reports_a_screensaver_that_would_not_end():
    assert call(FakeDevice(dreaming=True), "dismiss_screensaver") is False


@pytest.mark.parametrize("dreaming, expected", [(True, True), (False, False)])
def test_samsung_state_reports_dreaming_only_for_a_real_screensaver(dreaming, expected):
    state = call(FakeDevice(dreaming=dreaming), "get_samsung_screen_state")
    assert (state == "DREAMING") is expected
