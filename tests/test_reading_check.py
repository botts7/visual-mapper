"""Publish a reading only if two others agree (issue #27).

Whole flows through the real FlowExecutor and SensorManager. The fake phone has
an overview and a detail page, which can each show another charge level.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError
from test_sensor_freshness import png_bytes

DEVICE = "192.0.2.10:5555"
APP = "com.example.car"
MAIN = f"{APP}/.Main"
OPEN = {"step_type": "tap", "strict": True, "element": {"text": "Details"}}
BACK = {"step_type": "go_back"}


def read(*sensor_ids):
    return {"step_type": "capture_sensors", "sensor_ids": list(sensor_ids)}


def compare(**kwargs):
    return {
        "step_type": "compare_sensors",
        "compare_sensor_ids": ["soc", "detail_soc"],
        "dependent_sensor_ids": ["error"],
        **kwargs,
    }


REREAD = [BACK, read("soc"), OPEN, read("detail_soc", "error")]
STEPS = [read("soc", "range"), OPEN, read("detail_soc", "error")]


@pytest.fixture(scope="module")
def env():
    backend = Path(__file__).resolve().parents[1] / "backend"
    package = ModuleType("_reading_check_tests")
    package.__path__ = [str(backend / "core" / "flows")]
    with pytest.MonkeyPatch.context() as mp, patch.dict(
        sys.modules, {package.__name__: package}
    ):
        mp.syspath_prepend(str(backend))
        load = importlib.import_module
        yield SimpleNamespace(
            executor=load(f"{package.__name__}.flow_executor"),
            models=load(f"{package.__name__}.flow_models"),
            sensors=load("core.sensors.sensor_models"),
            manager=load("core.sensors.sensor_manager"),
            extractor=load("core.sensors.text_extractor").TextExtractor(),
            check=load("utils.reading_check"),
        )


def element(resource_id, text, y):
    bounds = {"x": 0, "y": y, "width": 1000, "height": 100}
    return {
        "resource_id": resource_id,
        "text": text,
        "class": "android.widget.TextView",
        "bounds": bounds,
        "clickable": resource_id == "open",
        "clickable_self": resource_id == "open",
        "enabled": True,
        "visible": True,
        "content_desc": "",
        "package": APP,
        "path": f"0.{y}",
    }


class Phone:
    """`visits`: what the two pages show, one dict per visit to the overview."""

    def __init__(self, *visits, tap_works=True):
        self.visits = list(visits)
        self.page = "overview"
        self.log = []
        self.fresh = []
        self.tap_works = tap_works
        self.devices = {}

    async def get_current_activity(self, _device):
        return MAIN

    async def capture_screenshot(self, _device):
        return png_bytes()

    async def get_ui_elements(self, _device, force_refresh=False, **_kwargs):
        self.fresh.append(force_refresh)
        shown = self.visits[0]
        ids = ("soc", "range") if self.page == "overview" else ("detail_soc", "error")
        elements = [
            element(i, shown[i], 200 * n + 200)
            for n, i in enumerate(ids)
            if shown.get(i) is not None
        ]
        if self.page == "overview" and self.tap_works:
            elements.append(element("open", "Details", 1000))
        return elements

    async def tap(self, _device, _x, _y):
        self.log.append("open")
        self.page = "detail"

    async def keyevent(self, _device, key):
        self.log.append(str(key))
        self.page = "overview"
        if len(self.visits) > 1:
            self.visits.pop(0)


def visit(soc="68 %", detail="68 %", error="none", range="300 km"):
    return {"soc": soc, "detail_soc": detail, "error": error, "range": range}


class Run:
    def __init__(self, env, path, untracked=()):
        self.env = env
        self.path = path
        m = env.sensors
        for sensor_id in ("soc", "detail_soc", "error", "range"):
            text = sensor_id == "error"
            self.sensors().create_sensor(
                m.SensorDefinition(
                    sensor_id=sensor_id,
                    device_id=DEVICE,
                    friendly_name=sensor_id,
                    source=m.SensorSource(
                        source_type="element", element_resource_id=sensor_id
                    ),
                    extraction_rule=m.TextExtractionRule(
                        method="exact" if text else "numeric"
                    ),
                    update_interval_seconds=60,
                    track_freshness=sensor_id not in untracked,
                )
            )

    def sensors(self):
        return self.env.manager.SensorManager(str(self.path))

    def status(self, sensor_id):
        sensor = self.sensors().get_sensor(DEVICE, sensor_id)
        f = sensor.freshness
        return (
            sensor.current_value,
            f and f.capture_status,
            f and f.failure_reason,
        )

    def meanwhile(self, manager, sensor):
        """What happens during a wait step."""

    async def wait(self, *_):
        manager = self.sensors()
        self.meanwhile(manager, manager.get_sensor(DEVICE, "error"))
        return True

    def __call__(self, phone, steps, force=True, **options):
        ex = object.__new__(self.env.executor.FlowExecutor)
        ex.adb_bridge = phone
        ex.sensor_manager = self.sensors()
        ex.text_extractor = self.env.extractor
        ex.flow_manager = ex.execution_history = Mock()
        ex.performance_monitor = None
        ex._variable_context = {}
        ex._session_captured_sensors = {}
        ex.published = {}

        async def publish(updates):
            for sensor, value in updates:
                ex.published.setdefault(sensor.sensor_id, []).append(value)
            return {"success": len(updates), "failed": 0}

        ex.mqtt_manager = SimpleNamespace(
            publish_discovery=AsyncMock(),
            publish_state_batch=AsyncMock(side_effect=publish),
            publish_attributes=AsyncMock(return_value=True),
        )

        def find_element(ui_elements, resource_id, **_kwargs):
            for item in ui_elements:
                if item["resource_id"] == resource_id:
                    return SimpleNamespace(
                        found=True,
                        method="stored_bounds",
                        confidence=1.0,
                        bounds=None,
                        message="",
                        element=item,
                    )
            return SimpleNamespace(found=False, message="not on this screen")

        ex.element_finder = SimpleNamespace(find_element=find_element)
        ex.step_handlers = {
            "tap": ex._execute_tap,
            "go_back": ex._execute_go_back,
            "wait": self.wait,
            "capture_sensors": ex._execute_capture_sensors,
            "compare_sensors": ex._execute_compare_sensors,
            "conditional": ex._execute_conditional,
        }
        flow = self.env.models.SensorCollectionFlow(
            flow_id="flow",
            device_id=DEVICE,
            name="Flow",
            steps=steps,
            auto_sleep_after=False,
            start_from_current_screen=True,
            **{"stop_on_error": False, "auto_wake_before": False, **options},
        )
        with patch("asyncio.sleep", AsyncMock()):
            result = asyncio.run(ex.execute_flow(flow, force_execute=force))
        self.published = ex.published
        self.history = ex.execution_history
        return result


@pytest.fixture
def run(env, tmp_path):
    return Run(env, tmp_path)


# ---------- agreeing and not agreeing ----------


def test_agreeing_readings_publish_everything(run):
    result = run(Phone(visit()), [*STEPS, compare()])
    assert result.success, result.error_message
    assert run.published["error"] == ["none"]
    assert run.status("error") == ("none", "ok", None)
    assert "agree" in result.step_results[-1].details["comparison"]


def test_a_mismatch_holds_back_only_the_dependent_reading(run):
    run(Phone(visit()), [*STEPS, compare()])
    result = run(
        Phone(visit(detail="60 %", error="old fault", range="290 km")),
        [*STEPS, compare()],
    )
    assert "error" not in run.published
    assert {"soc", "detail_soc", "range"} <= set(run.published)
    assert run.status("error") == ("none", "failed", "readings_disagree")
    assert run.status("range")[1] == "ok"
    assert not result.success and result.partial_success
    assert "error" not in result.captured_sensors
    assert "soc = 68" in result.error_message and "60" in result.error_message


def test_tolerance_is_absolute(run):
    phone = visit(detail="67 %")
    run(Phone(phone), [*STEPS, compare()])
    assert "error" not in run.published
    run(Phone(phone), [*STEPS, compare(compare_tolerance=0.9)])
    assert "error" not in run.published
    run(Phone(phone), [*STEPS, compare(compare_tolerance=1)])
    assert run.published["error"] == ["none"]


def test_values_are_compared_as_numbers(env):
    number = env.check.as_number
    assert number("68") == number(68.0) == number("68.0 %")
    assert all(
        number(v) is None for v in (None, "", "68 km", True, "nan", "inf", "unknown")
    )


def test_decimals_are_compared_exactly(env):
    step = env.models.FlowStep(**compare(compare_tolerance=0.1))
    check = env.check.ReadingCheck([step])
    check.note("soc", 0.3)
    check.note("detail_soc", 0.2)
    assert check.compare(step)[0] is None  # 0.3 - 0.2 is less exact as floats


@pytest.mark.parametrize("lost", ["soc", "detail"])
def test_a_missing_reading_is_not_agreement(run, lost):
    run(Phone(visit()), [*STEPS, compare()])  # An old value must not stand in
    phone = Phone(visit(**{lost: None}))
    result = run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert "error" not in run.published
    assert run.status("error") == ("none", "failed", "comparison_incomplete")
    assert not result.success
    assert phone.log == ["open"]  # Reading again is only for a mismatch


def test_a_fallback_is_not_a_reading(env, tmp_path):
    run = Run(env, tmp_path, untracked=("soc",))
    manager = run.sensors()
    sensor = manager.get_sensor(DEVICE, "soc")
    sensor.extraction_rule.fallback_value = "68"
    manager.update_sensor(sensor)
    run(Phone(visit(soc="--")), [*STEPS, compare()])
    assert run.published["soc"] == ["68"]
    assert "error" not in run.published


def test_a_later_failed_read_voids_the_earlier_one(run):
    steps = [*STEPS, BACK, read("soc"), compare()]
    run(Phone(visit(), visit()), steps)
    assert "error" in run.published
    # Same sensor again, gone from the screen this time. The session cache would
    # hide that, so ask for it the way a second reading does.
    check = run.env.check.ReadingCheck([])
    check.note("soc", 68)
    check.note_failure("soc")
    assert not check._values and check.is_missed("soc")


# ---------- one more reading ----------


def test_reading_again_settles_a_mismatch(run):
    phone = Phone(visit(detail="60 %", error="old fault"), visit(error="new"))
    result = run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert result.success, result.error_message
    assert run.published["error"] == ["new"]
    assert run.status("error") == ("new", "ok", None)
    assert result.captured_sensors["error"] == "new"
    assert run.published["detail_soc"][-1] in ("68", 68, 68.0)


def test_reading_again_happens_once(run):
    phone = Phone(visit(detail="60 %"), visit(detail="61 %"), visit())
    result = run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert phone.log.count("open") == 2
    assert "error" not in run.published
    assert run.status("error")[1:] == ("failed", "readings_disagree")
    sensor = run.sensors().get_sensor(DEVICE, "error")
    assert sensor.freshness.consecutive_failures == 1
    assert not result.success


def test_agreeing_readings_are_not_read_again(run):
    phone = Phone(visit())
    run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert phone.log == ["open"]


def test_a_dependent_reading_lost_the_second_time_counts_once(run):
    phone = Phone(visit(detail="60 %", error="old fault"), visit(error=None))
    result = run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert "error" not in run.published
    assert run.status("error")[1:] == ("failed", "element_not_found")
    sensor = run.sensors().get_sensor(DEVICE, "error")
    assert sensor.freshness.consecutive_failures == 1
    assert "error" not in result.captured_sensors


def test_a_value_from_before_does_not_count_the_second_time(run):
    phone = Phone(visit(detail="60 %"), visit())
    screenshot = phone.capture_screenshot

    async def fails_on_the_second_visit(device):
        again = phone.page == "overview" and len(phone.visits) == 1
        return None if again else await screenshot(device)

    phone.capture_screenshot = fails_on_the_second_visit
    result = run(phone, [*STEPS, compare(reread_steps=REREAD), BACK])
    assert "error" not in run.published
    assert run.status("error")[1:] == ("failed", "comparison_incomplete")
    assert phone.log.count("open") == 1  # No need to go on, and the flow stops
    assert result.stop_flow and len(phone.log) == 2


def test_the_flow_stops_if_the_way_back_fails(run):
    phone = Phone(visit(detail="60 %"), visit())
    steps = [*STEPS, compare(reread_steps=[BACK, BACK, *REREAD[1:]]), BACK]

    real_key = phone.keyevent

    async def lose_the_button(device, key):
        phone.tap_works = False
        await real_key(device, key)

    phone.keyevent = lose_the_button
    result = run(phone, steps)
    assert not result.success and not result.partial_success
    assert "error" not in run.published
    assert run.status("error")[1] == "failed"
    assert len(phone.log) == 3  # open, back, back, then nothing more


def test_a_failed_second_capture_keeps_its_own_reason(run):
    phone = Phone(visit(detail="60 %"), visit())
    screenshot = phone.capture_screenshot

    async def fails_on_the_last_page(device):
        last = phone.page == "detail" and len(phone.visits) == 1
        return None if last else await screenshot(device)

    phone.capture_screenshot = fails_on_the_last_page
    run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert run.status("error")[1:] == ("failed", "screenshot_failed")
    sensor = run.sensors().get_sensor(DEVICE, "error")
    assert sensor.freshness.consecutive_failures == 1


@pytest.mark.parametrize("activity", [None, MAIN])
def test_reading_again_never_restarts_the_app(run, activity):
    phone = Phone(visit(detail="60 %"), visit())
    phone.launch_app = AsyncMock(return_value=True)
    phone.stop_app = AsyncMock()

    async def current(_device):
        return MAIN if len(phone.visits) == 2 else "launcher/.Launcher"

    phone.get_current_activity = current
    again = [dict(step) for step in REREAD]
    again[1].update(screen_package=APP, screen_activity=activity)
    result = run(phone, [*STEPS, compare(reread_steps=again)])
    phone.launch_app.assert_not_awaited()
    phone.stop_app.assert_not_awaited()
    assert "error" not in run.published and not result.success


# ---------- sensors that change while they are held back ----------


@pytest.mark.parametrize("detail", ["68 %", "60 %"])
def test_an_edit_meanwhile_is_kept(run, detail):
    phone = Phone(visit(detail=detail))
    edit = {"step_type": "wait", "duration": 1}
    steps = [*STEPS, edit, compare()]
    run.meanwhile = lambda manager, sensor: (
        setattr(sensor, "friendly_name", "Renamed"),
        manager.update_sensor(sensor),
    )
    run(phone, steps)
    assert run.sensors().get_sensor(DEVICE, "error").friendly_name == "Renamed"
    assert run.status("error")[1] == ("ok" if detail == "68 %" else "failed")


@pytest.mark.parametrize("detail", ["68 %", "60 %"])
def test_a_sensor_deleted_meanwhile_stays_gone(run, detail):
    steps = [*STEPS, {"step_type": "wait", "duration": 1}, compare()]
    run.meanwhile = lambda manager, _sensor: manager.delete_sensor(DEVICE, "error")
    result = run(Phone(visit(detail=detail)), steps)
    assert "error" not in run.published
    assert run.sensors().get_sensor(DEVICE, "error") is None
    assert result.success is (detail == "68 %")


def test_a_cancelled_flow_marks_held_readings(run):
    def cancel(*_):
        raise asyncio.CancelledError

    run.meanwhile = cancel
    with pytest.raises(asyncio.CancelledError):
        run(Phone(visit()), [*STEPS, {"step_type": "wait", "duration": 1}, compare()])
    assert run.status("error")[1:] == ("failed", "not_compared")


# ---------- when the step is not reached, and nesting ----------


def test_readings_are_not_published_if_the_flow_ends_early(run):
    run(Phone(visit()), [*STEPS, {"step_type": "unknown_step"}, compare()],
        stop_on_error=True)
    assert "error" not in run.published
    assert run.status("error")[1:] == ("failed", "not_compared")


@pytest.mark.parametrize("detail, published", [("68 %", True), ("60 %", False)])
def test_inside_a_conditional(run, detail, published):
    nested = {
        "step_type": "conditional",
        "condition": "screen_activity:.Main",
        "true_steps": [compare()],
    }
    result = run(Phone(visit(detail=detail)), [*STEPS, nested])
    assert ("error" in run.published) is published
    assert result.success is published


def test_a_branch_that_is_not_taken_is_no_success(run):
    nested = {
        "step_type": "conditional",
        "condition": "screen_activity:.Other",
        "true_steps": [compare()],
    }
    result = run(Phone(visit()), [*STEPS, nested])
    assert run.status("error")[1:] == ("failed", "not_compared")
    assert not result.success and result.failed_step == 3
    assert "error" in result.error_message


def test_a_retried_conditional_does_not_repeat_a_settled_comparison(run):
    nested = {
        "step_type": "conditional",
        "condition": "screen_activity:.Main",
        "true_steps": [{"step_type": "wait", "duration": 1}, compare()],
        "retry_on_failure": True,
    }
    run.meanwhile = Mock()
    run(Phone(visit(detail="60 %")), [*STEPS, nested])
    run.meanwhile.assert_called_once()


def test_a_withheld_value_is_not_in_the_results(run):
    steps = [*STEPS, compare(), read("error")]
    result = run(Phone(visit(detail="60 %", error="old fault")), steps)
    assert "error" not in result.captured_sensors
    assert "old fault" not in result.model_dump_json()


@pytest.mark.parametrize("field", ["compare_sensor_ids", "dependent_sensor_ids"])
def test_a_mistyped_sensor_fails_the_step(run, field):
    wrong = compare(**{field: ["soc", "detail_soc", "eror"]})
    result = run(Phone(visit()), [*STEPS, wrong])
    assert not result.success and "eror" in result.error_message


def test_a_reading_after_the_comparison_follows_its_result(run):
    steps = [read("soc"), OPEN, read("detail_soc"), compare(), read("error")]
    run(Phone(visit()), steps)
    assert run.published["error"] == ["none"]
    run(Phone(visit(detail="60 %", error="old fault")), steps)
    assert "error" not in run.published
    assert run.status("error") == ("none", "failed", "readings_disagree")


# ---------- readings from this run only ----------


def test_compared_sensors_are_read_even_if_not_due(run):
    run(Phone(visit()), [*STEPS, compare()], force=False)
    phone = Phone(visit(error="new"))
    result = run(phone, [*STEPS, compare()], force=False)
    assert result.success, result.error_message
    assert run.published["error"] == ["new"]
    assert "range" not in run.published  # Not part of it, so not due yet


def test_no_step_is_skipped_as_not_due(env):
    ex = object.__new__(env.executor.FlowExecutor)
    ex.sensor_manager = SimpleNamespace(
        get_sensor=lambda *_: SimpleNamespace(sensor_id="x")
    )
    ex._sensor_needs_update = lambda *_: (False, 60)

    def skipped(*steps):
        steps = [env.models.FlowStep(**s) for s in (BACK, read("soc"), *steps)]
        flow = SimpleNamespace(
            device_id=DEVICE, steps=steps, update_interval_seconds=60
        )
        return ex._analyze_skippable_steps(flow)

    assert skipped()
    assert not skipped(compare())


def test_the_screen_is_read_fresh(run):
    phone = Phone(visit())
    run(phone, [*STEPS, compare()])
    assert all(phone.fresh)


def test_flows_without_a_comparison_are_unchanged(run):
    phone = Phone(visit(detail="60 %"))
    result = run(phone, STEPS)
    assert result.success and run.published["error"] == ["none"]
    assert not phone.fresh[0]


# ---------- saving ----------


@pytest.mark.parametrize(
    "change, message",
    [
        ({"compare_sensor_ids": ["soc", "soc"]}, "two different"),
        ({"dependent_sensor_ids": []}, "dependent_sensor_ids"),
        ({"compare_tolerance": -1}, "greater than"),
        ({"retry_on_failure": True}, "can't be retried"),
        ({"reread_steps": [read("soc")]}, "detail_soc, error again"),
        ({"reread_steps": [read("soc", "detail_soc")]}, "error again"),
        ({"reread_steps": [{"step_type": "launch_app", "package": APP}]}, "launch"),
        ({"reread_steps": [{"step_type": "pull_refresh"}]}, "pull_refresh"),
        ({"reread_steps": [{"step_type": "execute_action"}]}, "execute_action"),
        ({"reread_steps": [{"step_type": "tap", "x": 1, "y": 1}]}, "strict"),
        (
            {"reread_steps": [{"step_type": "wait", "validate_timestamp": True}]},
            "refresh",
        ),
    ],
)
def test_a_bad_step_is_refused(env, change, message):
    with pytest.raises(ValidationError, match=message):
        env.models.FlowStep(**compare(**change))


@pytest.mark.parametrize(
    "steps, message",
    [
        ([compare(), compare()], "only one"),
        ([{"step_type": "loop", "iterations": 2, "loop_steps": [compare()]}], "loop"),
    ],
)
def test_a_bad_flow_is_refused(env, steps, message):
    with pytest.raises(ValidationError, match=message):
        env.models.SensorCollectionFlow(
            flow_id="f", device_id=DEVICE, name="F", steps=steps
        )


def test_the_api_accepts_it_and_keeps_every_field(env):
    service = importlib.import_module("services.flow_service")
    step = compare(compare_tolerance=1, reread_steps=REREAD)
    data = {"flow_id": "f", "device_id": DEVICE, "name": "F", "steps": [*STEPS, step]}
    validate = service.FlowService._validate_flow_data
    checker = SimpleNamespace()
    checker._validate_flow_data = lambda flow: validate(checker, flow)
    validate(checker, data)
    flow = env.models.SensorCollectionFlow(**data)
    saved = env.models.SensorCollectionFlow(**flow.model_dump(mode="json")).steps[-1]
    assert saved.compare_tolerance == 1
    assert [s.step_type for s in saved.reread_steps] == [
        s["step_type"] for s in REREAD
    ]
    bad = {**data, "steps": [compare(reread_steps=[{"step_type": "nonsense"}])]}
    with pytest.raises(service.HTTPException):
        validate(checker, bad)


def test_the_companion_app_never_runs_it(env):
    scheduler = importlib.import_module("core.flows.flow_scheduler")
    router = object.__new__(scheduler.ExecutionRouter)
    router._execute_on_server = AsyncMock(return_value="server")
    flow = SimpleNamespace(
        flow_id="f",
        execution_method="android",
        steps=[env.models.FlowStep(**compare())],
    )
    assert asyncio.run(router.execute_flow(flow)) == "server"


def test_the_real_constructor_knows_the_step(env, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cls = env.executor.FlowExecutor
    ex = cls(
        *[Mock() for _ in range(6)], execution_history=Mock(), navigation_manager=Mock()
    )
    handler = ex.step_handlers["compare_sensors"]
    assert handler.__func__ is cls._execute_compare_sensors


@pytest.mark.parametrize("unknown", ["", "PopupWindow:1a2b"])
def test_a_second_reading_does_not_need_a_known_app(run, unknown):
    class Busy(Phone):
        async def get_current_activity(self, _device):
            return unknown if len(self.visits) == 1 else MAIN

    phone = Busy(visit(detail="60 %"), visit())
    assert run(phone, [*STEPS, compare(reread_steps=REREAD)]).success
    assert run.status("soc")[:2] == ("68", "ok")


def test_a_second_reading_after_the_app_had_to_be_opened(run):
    """Counted is the app that was read, not the one that was open before."""

    class Recovers(Phone):
        opened = False

        async def get_current_activity(self, _device):
            return MAIN if self.opened else "com.other/.Main"

        async def stop_app(self, *_):
            pass

        async def launch_app(self, *_):
            self.opened = True
            return True

    phone = Recovers(visit(detail="60 %"), visit())
    steps = [dict(s) for s in STEPS]
    steps[0]["screen_package"] = MAIN.split("/")[0]
    assert run(phone, [*steps, compare(reread_steps=REREAD)]).success
    assert run.status("soc")[:2] == ("68", "ok")


def test_a_second_reading_from_another_app_is_refused(run):
    """Ids like android:id/summary don't tell which app is open."""

    class OtherApp(Phone):
        async def get_current_activity(self, _device):
            away = "KEYCODE_BACK" in " ".join(self.log)
            return "com.other/.Main" if away else MAIN

    phone = OtherApp(visit(detail="60 %"), visit(soc="11 %", detail="11 %"))
    run(phone, [*STEPS, compare(reread_steps=REREAD)])
    assert run.published.get("soc") != ["11"]
    assert "11" not in run.published.get("soc", [])
    assert run.status("soc")[1:] == ("failed", "capture_error: the app is not open")
