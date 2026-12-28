"""
Visual Mapper - Screensaver (daydream) detection and dismissal over ADB.

Shared by ADBBridge.wake_screen, dismiss_screensaver and the Samsung state check.
"""

import asyncio
import logging
import re

logger = logging.getLogger(__name__)

POWER_STATE_COMMAND = "dumpsys power | grep mWakefulness"

# Only the wakefulness value counts. An awake Samsung also prints
# "mKeepDreamingWhenUnplugging=false", so a plain "Dreaming" search is always true.
_DREAMING = re.compile(r"\bmWakefulness=Dreaming\b")

# Gentle ways to end a dream, tried in order. None of them stops an app.
_STOP_DREAM_COMMANDS = (
    "input keyevent 224",  # KEYCODE_WAKEUP
    "service call dreams 2",  # IDreamManager.awaken()
    "input keyevent 3",  # KEYCODE_HOME, only ends the dream while dreaming
)

# Last resort. The clock app comes last because a force-stop can cancel the
# user's alarms and timers.
_SCREENSAVER_PACKAGES = (
    "com.neilturner.aerialviews",  # Aerial Views
    "com.android.dreams.basic",
    "com.amazon.bueller.photos",  # Amazon Fire TV
    "com.google.android.deskclock",
)

_CHECKS_PER_COMMAND = 4
_CHECK_INTERVAL = 0.25  # seconds


def is_dreaming(power_state: str) -> bool:
    """True only if `dumpsys power` output reports a running screensaver."""
    return bool(_DREAMING.search(power_state or ""))


async def screensaver_active(conn) -> bool:
    """Ask the device whether a screensaver is running."""
    return is_dreaming(await conn.shell(POWER_STATE_COMMAND))


async def _run_and_check(conn, command: str) -> bool:
    """Run one command, then return True once the screensaver has ended."""
    try:
        await conn.shell(command)
    except Exception as e:
        logger.debug(f"[Screensaver] '{command}' failed: {e}")
    for _ in range(_CHECKS_PER_COMMAND):
        await asyncio.sleep(_CHECK_INTERVAL)
        if not await screensaver_active(conn):
            return True
    return False


async def stop_screensaver(conn) -> bool:
    """
    End a running screensaver, gentlest method first.

    Call only when screensaver_active() is true. Apps are force-stopped only if
    the screensaver survives every gentle method, one at a time.

    Returns:
        True if the screensaver ended
    """
    for command in _STOP_DREAM_COMMANDS:
        if await _run_and_check(conn, command):
            logger.info(f"[Screensaver] Ended with '{command}'")
            return True

    for package in _SCREENSAVER_PACKAGES:
        if await _run_and_check(conn, f"am force-stop {package}"):
            logger.warning(f"[Screensaver] Ended by force-stopping {package}")
            return True

    logger.warning("[Screensaver] Still active after every method")
    return False
