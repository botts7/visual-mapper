"""Leaving out a page with nothing due must not put later steps on a wrong screen.

The taps that led to such a page were left out, but not the "go back" after it,
which then left the app. A page opened from it lost the tap it needed.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_reading_check import (  # noqa: F401  (env and run are fixtures)
    BACK,
    DEVICE,
    Phone,
    env,
    read,
    run,
    visit,
)
from test_sensor_due import START, TAP, clock, interval  # noqa: F401

# One letter per step. Captures: D has a sensor that is due, n has none.
KINDS = {
    "L": "launch_app",
    "H": "go_home",
    "t": "tap",
    "s": "swipe",
    "w": "wait",
    "b": "go_back",
    "v": "validate_screen",
    "x": "text",
    "c": "conditional",
    "R": "restart_app",
    "D": "capture_sensors",
    "n": "capture_sensors",
}


@pytest.mark.parametrize(
    "flow, runs",
    [
        # Nothing due at all
        ("Lntn", "L"),
        ("Lwtwsnb", "L"),
        ("Ltnbtnb", "L"),
        # A complete visit in the middle
        ("LtnbtDb", "LtDb"),
        ("LtwswnwbtDb", "LtDb"),
        ("LttnbbtDb", "LtDb"),
        ("LtnsnbtD", "LtD"),
        ("LtntnbbtD", "LtD"),
        ("LstnbtD", "LstD"),  # The first page stays scrolled
        ("LDtnbtD", "LDtD"),
        # The later page is reached through the one with nothing due
        ("LtntD", "LttD"),
        ("LntD", "LtD"),
        ("LtnD", "LtD"),
        ("LtntDbb", "LttDbb"),
        # One of the taps may not have opened a page
        ("LttnbtD", "LttbtD"),
        ("LtDtnbtD", "LtDtbtD"),
        # Pages at the end
        ("LtDbtnb", "LtDb"),
        ("LtDtn", "LtD"),
        ("LtDbtnbtn", "LtDb"),
        # The tap may be a tab, then "go back" leaves the first page
        ("LtDtnb", "LtDtb"),
        ("LtDtnbb", "LtDtbb"),
        # The next run may start where this one ends
        ("LsDns", "LsDs"),
        # Other steps can open a page too
        ("LxtnbtD", "LxtbtD"),
        ("LxbtnbtD", "LxbtD"),
        ("LvtnbtD", "LvtD"),
        ("Dbn", "Db"),
        ("Lnb", "Lb"),
        # A step that has to run, on the page where it was recorded
        ("Ltnt", "Ltt"),
        ("LtnxbtD", "LtxbtD"),
        ("Ltvn", "Ltv"),
        ("Ltnbx", "Lx"),
        # Opening an app starts over
        ("LtnLtD", "LLtD"),
        ("LtnHLtD", "LHLtD"),
        ("LtntDLtn", "LttDL"),
        # A condition may open any number of pages
        ("LcbtnbtD", "LcbtbtD"),
        ("LcLtnbtDb", "LcLtbtDb"),
        # A tap after the last reading of a page is there for what it does
        ("LtntbbtDb", "LttbbtDb"),
        # A swipe may open a panel, which "go back" closes
        ("Lsnb", "Lsb"),
        # Nothing due, and the next run starts on the same page
        ("snb", ""),
        ("tnb", ""),
        # No app is opened, so the next run starts on the tab where this one ends
        ("tDtn", "tDt"),
        # Such a flow may also start on another page than the first
        ("tnbtD", "tbtD"),
        ("tnbtDb", "tDb"),
        # Without anything to leave out
        ("LtDbtD", "LtDbtD"),
        ("Ltsb", "Ltsb"),
        ("", ""),
    ],
)
def test_which_steps_run(env, flow, runs):  # noqa: F811
    steps = [SimpleNamespace(step_type=KINDS[letter]) for letter in flow]
    idle = {i for i, letter in enumerate(flow) if letter == "n"}
    skip = env.executor.page_skip.steps_to_skip(steps, idle)
    assert "".join(c for i, c in enumerate(flow) if i not in skip) == runs


@pytest.mark.parametrize(
    "flow, runs",
    [
        # Ends on another page, where opening the app does nothing
        ("LtnbtD", "LtbtD"),
        ("LtDLtnbtDb", "LtDLtbtDb"),
        # Ends on the first page, or the app is really restarted
        ("LtnbtDb", "LtDb"),
        ("RtnbtD", "RtD"),
    ],
)
def test_opening_an_app_that_shows_its_screen_already(env, flow, runs):  # noqa: F811
    steps = [
        SimpleNamespace(step_type=KINDS[letter], screen_activity="com.car/.Main")
        for letter in flow
    ]
    idle = {i for i, letter in enumerate(flow) if letter == "n"}
    skip = env.executor.page_skip.steps_to_skip(steps, idle)
    assert "".join(c for i, c in enumerate(flow) if i not in skip) == runs


def test_a_flow_that_starts_anywhere_opens_its_pages(env):  # noqa: F811
    steps = [SimpleNamespace(step_type=KINDS[letter]) for letter in "LtnbtD"]
    skip = env.executor.page_skip.steps_to_skip(steps, {2}, resets_app=False)
    assert skip == {2}


class Pages(Phone):
    """Taps open one page after the other, back closes the last one."""

    depth = 0

    def __init__(self, first="overview"):
        super().__init__(visit())
        self.first = first
        self.page = first

    def show(self, change):
        self.depth += change
        other = {"overview": "detail", "detail": "overview"}[self.first]
        self.page = [self.first, other, self.first][self.depth]

    async def tap(self, *_):
        self.log.append("tap")
        self.show(1)

    async def keyevent(self, *_):
        self.log.append("back")
        assert self.depth, "left the app"
        self.show(-1)


@pytest.mark.parametrize(
    "steps, first, log",
    [
        # overview on the start page, soc is not due
        ([TAP, read("soc"), BACK, TAP, read("range"), BACK], "detail", ["tap", "back"]),
        ([TAP, read("detail_soc"), TAP, read("range")], "overview", ["tap", "tap"]),
    ],
)
def test_the_due_page_is_read(clock, steps, first, log):  # noqa: F811
    run_ = clock.run
    interval(run_, 60, "range")
    now = clock.now
    for sensor_id in ("soc", "detail_soc"):
        manager = run_.sensors()
        sensor = manager.get_sensor(DEVICE, sensor_id)
        manager.update_sensor(
            sensor.model_copy(update={"last_updated": now - timedelta(seconds=5)})
        )
    phone = Pages(first)
    result = run_(phone, steps, force=False, update_interval_seconds=60)
    assert result.success, result.error_message
    assert set(run_.published) == {"range"}
    assert phone.log == log


@pytest.mark.parametrize("stop", [True, False])
def test_a_failed_step_is_in_the_history_once(run, stop):  # noqa: F811
    gone = {"step_type": "tap", "strict": True, "element": {"text": "Gone"}}
    steps = [read("soc"), gone, read("range")]
    result = run(Phone(visit()), steps, stop_on_error=stop)
    assert not result.success
    (log,) = run.history.add_execution.call_args.args
    assert [s.step_index for s in log.steps] == [0, 1]
    failed = log.steps[1]
    assert not failed.success and failed.error and failed.completed_at
    assert failed.duration_ms is not None


class Activities(Pages):
    """Every page has an activity of its own. Android reports a change late."""

    reported = 0

    async def get_current_activity(self, _device):
        asyncio.sleep.side_effect = self.wait  # Replaced by a mock in `run`
        self.reported = max(self.reported, self.depth)
        return f"com.example.car/.Page{self.reported}"

    async def wait(self, *_):
        self.reported = self.depth


@pytest.mark.parametrize(
    "steps, log",
    [
        ([TAP, read("range"), BACK], ["tap", "back"]),
        ([TAP, read("range")], ["tap", "back"]),
        ([TAP, BACK, TAP, read("range")], ["tap", "back", "tap", "back"]),
        ([TAP, BACK, TAP, BACK, read("detail_soc")], ["tap", "back", "tap", "back"]),
    ],
)
def test_backtrack_stops_on_the_page_where_the_flow_started(run, steps, log):  # noqa: F811
    phone = Activities("detail")
    result = run(phone, steps)
    assert result.success, result.error_message
    assert phone.log == log
    assert phone.depth == 0
