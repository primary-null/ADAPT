"""A synthetic phone and scrcpy window for `adapt desktop test`. No desktop or phone is needed."""
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop_steps
from adapt_adb import desktop_test as check
from adapt_adb.cli import app

PKG = "com.example.app"
STOP = f"am force-stop --user 0 {PKG}"
START = f"am start --display 7 --windowingMode 5 -n '{PKG}/.Main'"
MAIN = '  Display 0:\n    mDisplayId=0\n    mBaseDisplayInfo=DisplayInfo{"Built-in", displayId 0, real 1080 x 1920, density 400}'
DESK = '  Display 7:\n    mDisplayId=7\n    mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 7, real 1920 x 1080, density 160}'


class Child:
    def __init__(self):
        self.pid = 123
        self.actions = []
        self.ended = False
        self.stuck = False

    def poll(self):
        return 0 if self.ended else None

    def close(self):
        self.actions.append("close")
        self.ended = not self.stuck

    def wait(self, timeout):
        if not self.ended:
            raise subprocess.TimeoutExpired("scrcpy", timeout)
        return 0

    def kill(self):
        self.actions.append("kill")
        self.ended = True


class Phone:
    adb = Path("adb")
    serial = "SERIAL"

    def __init__(self, tmp_path):
        self.output = tmp_path / "pictures"
        self.flow = tmp_path / "app.flow.json"
        self.write_flow({"tool": "ui_wait", "args": {"text": "Ready"}})
        self.info = {"name": "Example", "model": "Example", "maker": "google", "api": 37, "one_ui": 0,
                     "freeform": True, "locked": False, "serial": self.serial}
        self.version = "5.2.0"
        self.reserved = self.busy = self.offline = self.stays_open = self.hide = False
        self.child = Child()
        self.argv = self.problem = None
        self.events = []
        self.bounds = (0, 28, 960, 1016)
        self.clamp = self.blank = False
        self.flow_result = {"ok": True}
        self.crash = "none_found"
        self.changed = None
        self.moves = 0
        self.answers = {
            "dumpsys window policy": "showing=false",
            "am get-current-user": "0",
            f"pm list packages -U --user 0 {PKG}": f"package:{PKG} uid:10123",
            f"dumpsys package {PKG}": f"  Package [{PKG}] (abc):\n    versionCode=12",
            f"pm path --user 0 {PKG}": "package:/example.apk",
            "cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER": f"{PKG}/.Main",
            "dumpsys window displays": "  Display: mDisplayId=7 (organized)\n    init=1920x1080 160dpi",
            START: "Starting: Intent",
            STOP: "",
        }

    def write_flow(self, step):
        self.flow.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Example", "package": PKG, "steps": [step]}),
                             encoding="utf-8")

    @contextmanager
    def reserve(self, identity, **kwargs):
        self.reserved = True
        try:
            yield
        finally:
            self.reserved = False

    def launch(self, argv, adb):
        assert self.reserved and adb == self.adb
        self.argv = argv
        self.events.append("launch")
        return self.child

    def activities(self):
        name = ".Other" if self.changed == "activity" and self.moves == 2 else ".Main"
        pid = 23 if self.changed == "process" and self.moves == 2 else 22
        record = f"        app=ProcessRecord{{a1 {pid}:{PKG}/u0a123}}"
        if self.changed == "unknown" and self.moves == 2:
            record = "        app=unreadable"
        desk = ("Display #7 (activities from top to bottom):\n"
                "  * Task{a1 #1 type=home U=0 visible=true mode=fullscreen}\n"
                "    * Hist  #0: ActivityRecord{c1 u0 com.example.home/.Home t1}\n")
        if self.changed == "gone" and self.moves == 2:
            return desk
        return (desk + "  * Task{a2 #42 type=standard U=0 visible=true mode=freeform}\n"
                + "    mBounds=Rect({}, {} - {}, {})\n".format(*self.bounds)
                + f"      * Hist  #0: ActivityRecord{{b2 u0 {PKG}/{name} t42}}\n{record}\n"
                + "Display #0 (activities from top to bottom):\n"
                + f"  * Hist  #0: ActivityRecord{{b3 u0 {PKG}/.Other t55}}")

    def query(self, args, **kwargs):
        assert self.reserved and args[0] == "shell"
        command = " ".join(args[1:])
        self.events.append(command)
        if self.offline:
            return {"status": "timeout", "text": None}
        if command in self.answers:
            text = self.answers[command]
        elif command == "dumpsys display":
            shown = self.busy or self.argv and not self.hide and (self.stays_open or not self.child.ended)
            text = f"Logical Displays: size=2\n{MAIN}\n{DESK}" if shown else f"Logical Displays: size=1\n{MAIN}"
        elif command.startswith("dumpsys activity activities"):
            text = self.activities()
        elif command.startswith("am task resize 42 "):
            self.moves += 1
            self.bounds = tuple(map(int, command.split()[4:]))
            if self.clamp and self.moves == 1:
                self.bounds = (0, 28, 1000, 1016)
            text = ""
        else:
            raise AssertionError(command)
        return {"status": "observed", "text": text}

    def read(self, adb, serial, display):
        assert (adb, serial, display) == (self.adb, self.serial, 7)
        labels = ["Ready", "Title", "Details", "Save"]
        if self.changed in {"few", "half"} and self.moves == 2:
            labels = labels[:1 if self.changed == "few" else 2]
        if self.changed == "no_content":
            labels = []
        return {"windows": [{"index": 0, "package": PKG}, {"index": 1, "package": "com.example.other"}],
                "nodes": [{"window": 0, "text": text} for text in labels] + [{"window": 1, "text": "Private"}]}

    def caller(self, display, package):
        assert (display, package) == (7, PKG)

        def call(tool, args):
            assert args["device"] == self.serial
            self.events.append(tool)
            return self.flow_result

        return call

    def save(self, adb, serial, surface, bounds, target):
        assert (adb, serial, surface, bounds) == (self.adb, self.serial, "surface-7", self.bounds)
        self.events.append(target.name)
        if self.problem == "offline":
            self.offline = True
            raise OSError("Disconnected.")
        if self.problem and target.name != "resize.png":
            raise self.problem
        target.touch()
        return {"path": str(target), "width": bounds[2] - bounds[0], "height": bounds[3] - bounds[1], "blank": self.blank}

    def sheet(self, shots, target):
        assert not self.reserved or self.child.ended
        assert all(path.is_file() for _, path in shots)
        target.touch()
        return target

    def mark(self, tool, args):
        assert tool == "log_mark" and args == {"device": self.serial}
        self.events.append("mark")
        return {"mark": "12-24 12:00:00.000"}

    def incident(self, adb, serial, package, mark):
        assert (adb, serial, package, mark) == (self.adb, self.serial, PKG, "12-24 12:00:00.000")
        self.events.append("crash")
        return {"kind": self.crash}


@pytest.fixture
def phone(monkeypatch, tmp_path):
    fake = Phone(tmp_path)
    monkeypatch.setattr(check.dev, "Session", lambda serial: fake)
    monkeypatch.setattr(check.dev_options, "_read_identity", lambda *args: check.dev_options.DeviceIdentity("SERIAL", "build", 0))
    monkeypatch.setattr(check.trial_run, "reserve", fake.reserve)
    monkeypatch.setattr(check.desktop_open, "_phones", lambda *args: [fake.info])
    monkeypatch.setattr(check.desktop, "_adb", lambda serial: fake.adb)
    monkeypatch.setattr(check.mirror, "_client", lambda path: (Path("scrcpy"), fake.version))
    monkeypatch.setattr(check.mirror, "launch_process", fake.launch)
    monkeypatch.setattr(check, "_close_window", lambda child: child.close())
    monkeypatch.setattr(check.rapid, "call_step_tool", fake.mark)
    monkeypatch.setattr(check.rapid, "_new_crash", fake.incident)
    monkeypatch.setattr(check.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(desktop_steps, "caller", fake.caller)
    monkeypatch.setattr(desktop_steps, "read", fake.read)
    shots = SimpleNamespace(surface_id=lambda shell, display: f"surface-{display}", save=fake.save, sheet=fake.sheet)
    monkeypatch.setattr(check, "desktop_shots", shots)
    return fake


def run(phone, *args, package=PKG):
    cmd = ["desktop", "test", "-s", "SERIAL", "--package", package, "--output", str(phone.output), "--json", *args]
    result = CliRunner().invoke(app, cmd)
    assert result.stdout, result.exception
    report = json.loads(result.stdout)
    assert report["exit_code"] == result.exit_code
    if (phone.output / "report.json").exists():
        assert json.loads((phone.output / "report.json").read_text(encoding="utf-8")) == report
    return report


def test_preview_and_all_option_checks_work_without_a_phone(phone, monkeypatch):
    monkeypatch.setattr(check.dev, "Session", lambda serial: pytest.fail("The preview contacted a phone."))
    report = run(phone, "--flow", str(phone.flow))
    assert report["status"] == "preview" and not report["mutations"] and not phone.output.exists()
    assert "Unsaved work" in report["summary"] and "really happen" in report["summary"]
    assert run(phone, package="*")["status"] == "refused"
    for text in ("", "left,left", "whole", "full,"):
        assert run(phone, "--sizes", text)["status"] == "refused"
    phone.write_flow({"tool": "app_stop", "args": {"package": PKG}})
    assert "Step 1" in run(phone, "--flow", str(phone.flow))["summary"]
    phone.flow.write_text("?", encoding="utf-8")
    assert run(phone, "--flow", str(phone.flow))["status"] == "refused"
    phone.output.mkdir()
    assert run(phone, "--yes")["status"] == "refused"
    assert not phone.events


@pytest.mark.parametrize("problem", ["locked", "old_android", "old_one_ui", "old_scrcpy", "missing", "busy", "unknown", "policy"])
def test_refuses_before_any_window_or_app_change(phone, problem):
    if problem == "locked":
        phone.info["locked"] = True
    elif problem == "old_android":
        phone.info["api"] = 35
    elif problem == "old_one_ui":
        phone.info.update(maker="samsung", one_ui=70100)
    elif problem == "old_scrcpy":
        phone.version = "5.0.0"
    elif problem == "missing":
        phone.answers[f"pm list packages -U --user 0 {PKG}"] = ""
    elif problem == "busy":
        phone.busy = True
    elif problem == "policy":
        phone.answers["dumpsys window policy"] = "unknown"
    else:
        phone.answers["dumpsys display"] = "something new"
    report = run(phone, "--yes")
    assert report["status"] == "refused" and report["exit_code"] == 2 and report["failure"]["id"]
    assert not phone.output.exists()
    assert not phone.argv and not report["mutations"] and STOP not in phone.events and START not in phone.events


def test_owns_exactly_one_desktop_and_runs_the_flow_at_each_size(phone):
    report = run(phone, "--flow", str(phone.flow), "--yes")
    assert report["status"] == "passed", report
    assert phone.argv == ["scrcpy", "-s", "SERIAL", "--new-display=1920x1080/160", "--no-audio", "--no-control",
                          "--window-title", "ADAPT Desktop Test - Example", "--vd-desktop-mode"]
    assert [row["size"] for row in report["sizes"]] == ["left", "right", "center", "full"]
    assert phone.events.count(START) == 4 and phone.events.count(STOP) == 5 and phone.moves == 5
    assert all(row["placed"] and row["flow"]["steps_run"] == 1 for row in report["sizes"])
    assert [event for event in phone.events if event in {"mark", START, "ui_wait", "crash"} or event.endswith(".png")] == [
        event for size in report["requested_sizes"] for event in ("mark", START, f"{size}.png", "ui_wait", f"{size}-after.png", "crash")
    ] + ["resize.png"]
    assert report["resize"]["texts_kept"] == 4 and "Private" not in json.dumps(report)
    assert Path(report["overview"]).exists() and (phone.output / "report.json").exists()
    assert phone.child.actions == ["close"] and not phone.reserved and report["cleanup"]["status"] == "confirmed"


def test_android_can_choose_another_size_and_earlier_scrcpy_omits_the_flag(phone):
    phone.clamp, phone.version = True, "5.1.0"
    report = run(phone, "--sizes", "left", "--yes")
    row = report["sizes"][0]
    assert report["status"] == "passed" and row["placed"] is False and not row["picture_after"]
    assert row["requested_bounds"] == [0, 28, 960, 1016] and row["bounds"] == [0, 28, 1000, 1016]
    assert "--vd-desktop-mode" not in phone.argv and "Android chose" in check._render(report)


@pytest.mark.parametrize(("changed", "expected"), [
    ("process", "failed"), ("activity", "failed"), ("gone", "failed"), ("unknown", "incomplete"),
    ("few", "check_by_eye"), ("half", "passed"),
])
def test_resize_compares_the_same_task_and_only_the_apps_text(phone, changed, expected):
    phone.changed = changed
    report = run(phone, "--sizes", "full", "--yes")
    assert report["resize"]["status"] == report["status"] == expected
    assert phone.events.count(START) == 1
    if expected == "failed":
        assert "lost its place" in report["resize"]["reason"] and report["exit_code"] == 1
    if expected == "check_by_eye":
        assert Path(report["resize"]["picture"]).exists() and report["exit_code"] == 0


@pytest.mark.parametrize(("problem", "expected"), [
    (OSError("Picture failed."), "incomplete"), (KeyboardInterrupt(), "cancelled"),
    (RuntimeError("Stopped."), "incomplete"), ("offline", "incomplete"),
])
def test_error_or_interrupt_still_stops_the_app_and_closes_only_the_owned_process(phone, problem, expected):
    phone.problem = problem
    phone.child.stuck = True
    report = run(phone, "--sizes", "center", "--yes")
    assert report["status"] == expected and report["exit_code"] == (130 if expected == "cancelled" else 2)
    assert phone.events.count(STOP) == 2 and phone.child.actions == ["close", "kill"] and not phone.reserved
    assert report["sizes"][0]["status"] == "incomplete" and not report["sizes"][0]["picture"]
    cleanup = report["cleanup"]
    if problem == "offline":
        assert not cleanup["app_stopped"] and not cleanup["display_gone"] and len(cleanup["problems"]) == 2
    else:
        assert cleanup["status"] == "confirmed"


def test_no_new_display_means_no_app_launch(phone):
    phone.hide = True
    report = run(phone, "--yes")
    assert report["status"] == "incomplete" and START not in phone.events and phone.child.ended
    assert "could not identify" in report["summary"]
    assert report["cleanup"]["display_gone"]


def test_desktop_that_outlives_scrcpy_is_not_confirmed_gone(phone):
    phone.stays_open = True
    report = run(phone, "--sizes", "right", "--yes")
    assert report["status"] == "incomplete" and not report["cleanup"]["display_gone"]
    assert "Reconnect" in check._render(report)


@pytest.mark.parametrize(("problem", "expected"), [
    ("java_crash", "failed"), ("unknown", "incomplete"), ("flow", "failed"),
    ("blank", "check_by_eye"), ("no_content", "incomplete"),
])
def test_size_evidence_is_never_silently_dropped(phone, problem, expected):
    if problem == "flow":
        phone.flow_result = {"error": "expect_not_met", "message": "Missing\x1b[31m label."}
    elif problem == "blank":
        phone.blank = True
    elif problem == "no_content":
        phone.changed = problem
    else:
        phone.crash = problem
    report = run(phone, "--flow", str(phone.flow), "--sizes", "right", "--yes")
    assert report["sizes"][0]["status"] == expected and report["status"] == expected
    if problem == "flow":
        assert report["sizes"][0]["reason"] == "Step 1: Missing label." and report["sizes"][0]["picture_after"]
    if problem == "no_content":
        assert "ui_wait" not in phone.events


def test_mirror_launch_still_returns_the_process_id(monkeypatch):
    child = Child()
    monkeypatch.setattr(check.mirror.subprocess, "Popen", lambda *args, **kwargs: child)
    assert check.mirror.launch_process(["scrcpy"], Path("adb")) is child
    assert check.mirror.launch(["scrcpy"], Path("adb")) == child.pid


def test_missing_second_picture_cannot_pass(phone):
    save = phone.save

    def save_before_only(adb, serial, surface, bounds, target):
        if target.name.endswith("-after.png"):
            raise ValueError("The second picture failed.")
        return save(adb, serial, surface, bounds, target)

    check.desktop_shots.save = save_before_only
    report = run(phone, "--flow", str(phone.flow), "--sizes", "center", "--yes")
    assert report["status"] == report["sizes"][0]["status"] == "incomplete"
    assert report["sizes"][0]["picture"] and report["sizes"][0]["picture_after"] is None
    assert "second picture" in check._render(report)


def test_unexpected_error_is_reported_after_cleanup(phone):
    phone.problem = LookupError("Unexpected.")
    report = run(phone, "--sizes", "left", "--yes")
    assert report["status"] == "incomplete" and report["cleanup"]["status"] == "confirmed"
    assert phone.child.ended and phone.events.count(STOP) == 2
