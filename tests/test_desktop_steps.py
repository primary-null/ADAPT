"""Offline tests for running flow steps inside a test window (`adapt_adb.desktop_steps`)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapt_adb import cli as _cli  # noqa: F401 - wires the command tree as the program does
from adapt_adb import desktop_steps, flow
from adapt_adb.mcp import agent_tools, tools
from adapt_adb.render.ui_summary import UiDumpError

PKG = "com.example.app"
ADB = Path("/mock/adb")
DEVICE = "SERIAL"
LISTING = "List of devices attached\nSERIAL\tdevice usb:1-1 product:example model:Example_Phone device:example transport_id:1\n"
ON = "Logical Displays: size=2\n  Display 0:\n    mDisplayId=0\n  Display 7:\n    mDisplayId=7\n"
OFF = "Logical Displays: size=1\n  Display 0:\n    mDisplayId=0\n"
ACTIVITIES = (
    "Display #7 (activities from top to bottom):\n"
    "  * Task{1a2b #12 type=standard A=10001:com.example.app U=0 visible=true mode=freeform}\n"
    "      * Hist  #0: ActivityRecord{3c4d u0 com.example.app/.MainActivity t12}\n"
    "Display #0 (activities from top to bottom):\n"
)
STARTED = "Status: ok\nLaunchState: COLD\nActivity: com.example.app/.MainActivity\nTotalTime: 120\nWaitTime: 130\n"
START = "shell am start -W --display 7 --windowingMode 5 -n com.example.app/.MainActivity"


class FakeAdb:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.displays = [ON]  # one per `dumpsys display`; the last one stays
        self.answers = {
            "shell cmd package resolve-activity": "priority=0\ncom.example.app/.MainActivity\n",
            "shell am start": STARTED,
            "shell dumpsys activity activities": ACTIVITIES,
            "shell date": "12-27_10:00:00.000\n",
            "shell getprop ro.build.version.sdk": "34\n",
            "shell pidof": "1234\n",
        }

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        words = [str(a) for a in argv][1:]
        if "devices" in words:
            return subprocess.CompletedProcess(argv, 0, LISTING, "")
        if words[:1] == ["-s"]:
            words = words[2:]
        text = " ".join(words)
        self.calls.append(text)
        if text == "shell dumpsys display":
            out = self.displays.pop(0) if len(self.displays) > 1 else self.displays[0]
            return subprocess.CompletedProcess(argv, 0, out, "")
        out = next((value for prefix, value in self.answers.items() if text.startswith(prefix)), "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    @property
    def sent(self) -> list[str]:
        """Everything that acts on the phone."""
        return [c for c in self.calls if c.startswith(("shell input", "shell am start", "shell am force-stop", "shell monkey"))]


class Screen:
    """A fake `capture_ui_summary` that records how it was called."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.screens = [[_node("OK")]]

    def __call__(self, adb_path: Path, serial: str, **kwargs: Any) -> dict[str, Any]:
        self.seen.append(kwargs)
        nodes = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        read: dict[str, Any] = {"nodes": nodes, "windows": [{"package": PKG}], "source": "helper", "total": len(nodes),
                                "truncated": False, "tree": {"ids": list(range(len(nodes))), "parents": [], "scrollable": []}}
        if kwargs.get("geometry"):
            read["geometry"] = {"screen": [0, 0, 800, 1200], "window": [0, 0, 800, 1200], "scrollables": []}
        return read


def _node(text: str) -> dict[str, Any]:
    return {"text": text, "content_desc": "", "resource_id": f"{PKG}:id/{text.lower()}", "bounds": [100, 200, 300, 260],
            "center": [200, 230], "clickable": True, "class": "android.widget.Button"}


@pytest.fixture
def adb(monkeypatch: pytest.MonkeyPatch) -> FakeAdb:
    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(tools, "resolve_adb", lambda: ADB)
    fake = FakeAdb()
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(desktop_steps, "_SLEEP", lambda seconds: None)
    return fake


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch) -> Screen:
    fake = Screen()
    monkeypatch.setattr(agent_tools, "capture_ui_summary", fake)
    return fake


def step(tool: str, **args: Any) -> dict[str, Any]:
    return {"tool": tool, "args": args}


def call(tool: str, **args: Any) -> dict[str, Any]:
    return desktop_steps.caller(7, PKG)(tool, {"device": DEVICE, **args})


# --- which steps are allowed ---------------------------------------------------------------------


def test_every_window_step_is_allowed():
    desktop_steps.check([
        step("app_launch", package=PKG), step("app_launch", package=PKG, activity=".Other"), step("key", key="BACK"),
        step("key", keys=["CTRL+A", "DEL", "CTRL+SHIFT+TAB", "ALT+DPAD_LEFT", "PAGE_DOWN"], repeat=2), step("type", text="hello"),
        step("ui_tap_text", text="OK", scroll_to=True), step("ui_wait", text="OK"), step("app_state", package=PKG),
        step("pause", duration_ms=10), step("log_mark"),
    ], PKG)


@pytest.mark.parametrize(("bad", "says"), [
    (step("tap", x=1, y=2), "ui_tap_text"),
    (step("swipe", x1=1, y1=2, x2=3, y2=4), "scroll_to"),
    (step("pinch", x=500, y=500, start_distance=100, end_distance=200), "ui_tap_text"),
    (step("app_open_link", uri="https://example.com"), "leave the test window"),
    (step("app_stop", package=PKG), "Remove this step"),
    (step("app_launch", package="com.example.other"), "the app under test"),
    (step("app_launch", package=PKG, activity="com.example.other/.Main"), "class of the app under test"),
    (step("made_up"), "cannot run in a test window"),
])
def test_steps_that_leave_the_window_are_refused(bad, says, adb):
    with pytest.raises(ValueError, match="Step 2 cannot run in a test window") as refused:
        desktop_steps.check([step("pause", duration_ms=1), bad], PKG)
    assert says in str(refused.value) and refused.value.failure_id == "desktop.flow_unsuitable"
    answer = call(bad["tool"], **bad["args"])
    assert answer["error"] == "flow_unsuitable" and answer.failure_id == "desktop.flow_unsuitable"
    assert adb.calls == []


@pytest.mark.parametrize("args", [
    {"key": "HOME"}, {"key": "home"}, {"key": "APP_SWITCH"}, {"key": "POWER"}, {"key": "VOLUME_UP"}, {"key": "VOLUME_MUTE"},
    {"key": "F5"}, {"key": "SLEEP"}, {"keys": ["TAB", "HOME"]}, {"keys": ["META+A"]}, {"keys": ["ALT+TAB"]},
    {"keys": ["ALT+SHIFT+TAB"]}, {"keys": ["CTRL+SPACE"]}, {"keys": ["CTRL+CTRL+A"]}, {"keys": "BACK"}, {"keys": []}, {},
])
def test_keys_that_leave_the_app_are_refused(args, adb):
    with pytest.raises(ValueError, match="Step 1"):
        desktop_steps.check([step("key", **args)], PKG)
    assert call("key", **args)["error"] == "flow_unsuitable"
    assert adb.calls == []


@pytest.mark.parametrize("display", [0, -1, None, True, "7"])
def test_the_phones_own_screen_is_never_a_test_window(display):
    with pytest.raises(ValueError, match="never 0"):
        desktop_steps.caller(display, PKG)
    with pytest.raises(ValueError, match="never 0"):
        desktop_steps.read(ADB, DEVICE, display)


def test_a_bad_package_is_refused():
    for action in (lambda: desktop_steps.check([], "com.example.*"), lambda: desktop_steps.caller(7, "not a package")):
        with pytest.raises(ValueError, match="application ID"):
            action()


# --- keys, text and touch name the display -------------------------------------------------------


def test_keys_and_text_go_to_the_display(adb):
    assert call("key", key="BACK")["ok"]
    assert call("key", keys=["CTRL+A", "DEL"])["ok"]
    assert call("type", text="hello")["ok"]
    assert adb.sent == [
        "shell input -d 7 keyevent KEYCODE_BACK",
        "shell input -d 7 keycombination KEYCODE_CTRL_LEFT KEYCODE_A",
        "shell input -d 7 keyevent KEYCODE_DEL",
        "shell input -d 7 text hello",
    ]


def test_tap_reads_and_taps_the_display(adb, screen):
    assert call("ui_tap_text", text="OK")["tapped"] == [200, 230]
    assert screen.seen[0]["display"] == 7
    assert adb.sent == ["shell input -d 7 tap 200 230"]


def test_without_a_display_the_tap_is_unchanged(adb, screen):
    assert agent_tools.tool_ui_tap_text(DEVICE, "OK")["ok"]
    assert agent_tools.tool_ui_wait(DEVICE, "OK")["met"]
    assert adb.sent == ["shell input tap 200 230"]
    assert all("display" not in seen for seen in screen.seen)
    assert "shell dumpsys display" not in adb.calls


def test_scroll_to_swipes_and_reads_on_the_display(adb, screen, monkeypatch):
    monkeypatch.setattr(agent_tools, "_SLEEP", lambda seconds: None)
    monkeypatch.setattr(agent_tools.ui_select, "scroll_swipe", lambda geometry: (400, 900, 400, 300))
    screen.screens = [[_node("Top")], [_node("OK")]]
    assert call("ui_tap_text", text="OK", scroll_to=True)["scroll_ended"] == "found"
    assert all(seen["display"] == 7 for seen in screen.seen)
    assert adb.sent == ["shell input -d 7 swipe 400 900 400 300 600", "shell input -d 7 tap 200 230"]


# --- a display that disappears -------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "args"), [
    ("key", {"key": "BACK"}), ("type", {"text": "hello"}), ("ui_tap_text", {"text": "OK"}), ("ui_wait", {"text": "OK"}),
    ("ui_wait", {"text": "Missing", "gone": True}), ("app_launch", {"package": PKG}),
])
def test_a_missing_display_is_an_error_and_nothing_is_sent(tool, args, adb, screen):
    adb.displays = [OFF]
    answer = call(tool, **args)
    assert answer["error"] == "unknown_display" and answer.failure_id == "mcp.display_unknown"
    assert adb.sent == []


def test_a_display_that_closes_before_a_scroll_stops_the_step(adb, screen, monkeypatch):
    monkeypatch.setattr(agent_tools.ui_select, "scroll_swipe", lambda geometry: (400, 900, 400, 300))
    screen.screens = [[_node("Top")]]
    adb.displays = [OFF]
    assert call("ui_tap_text", text="OK", scroll_to=True)["error"] == "unknown_display"
    assert adb.sent == []


def test_an_unreadable_display_list_sends_nothing(adb, screen):
    adb.displays = ["something else"]
    assert call("ui_tap_text", text="OK")["error"] == "unknown_display"
    assert adb.sent == []


# --- opening the app -----------------------------------------------------------------------------


def test_app_launch_opens_in_the_window_without_resizing(adb):
    result = call("app_launch", package=PKG)
    assert result["ok"] and result["foreground"] is True and result["total_time_ms"] == 120
    assert result["component"] == "com.example.app/.MainActivity"
    assert adb.sent == [START]
    assert not any("resize" in c for c in adb.calls)


def test_app_launch_uses_the_named_activity(adb):
    assert call("app_launch", package=PKG, activity=".Other", wait=False)["ok"]
    assert adb.sent == ["shell am start --display 7 --windowingMode 5 -n com.example.app/.Other"]
    assert not any("resolve-activity" in c for c in adb.calls)


def test_app_launch_that_lands_elsewhere_is_an_error(adb):
    adb.answers["shell dumpsys activity activities"] = "Display #7 (activities):\nDisplay #0 (activities):\n"
    result = call("app_launch", package=PKG)
    assert result["error"] == "app_launch_failed" and result["reason"] == "not_in_window"
    assert adb.calls.count("shell dumpsys activity activities") == desktop_steps.LAUNCH_CHECKS


def test_app_launch_with_an_unreadable_window_list_does_not_guess(adb):
    adb.answers["shell dumpsys activity activities"] = "unexpected"
    result = call("app_launch", package=PKG)
    assert result["ok"] and result["foreground"] is None


def test_app_launch_reports_a_start_error(adb):
    adb.answers["shell am start"] = "Error: Activity class does not exist.\n"
    result = call("app_launch", package=PKG)
    assert result["error"] == "app_launch_failed" and result["reason"] == "activity_or_package_not_found"
    assert result.failure_id == "app.launch_failed"


def test_app_launch_without_a_launcher_sends_nothing(adb):
    adb.answers["shell cmd package resolve-activity"] = "No activity found\n"
    assert call("app_launch", package=PKG)["error"] == "no_launcher_activity"
    assert adb.sent == []


# --- reading and whole flows ---------------------------------------------------------------------


def test_read_returns_the_desktops_screen(adb, screen):
    result = desktop_steps.read(ADB, DEVICE, 7)
    assert result["nodes"][0]["text"] == "OK" and result["windows"] == [{"package": PKG}]
    assert screen.seen[0]["display"] == 7 and adb.sent == []


def test_read_errors_are_payloads(adb, monkeypatch):
    def broken(*args: Any, **kwargs: Any) -> None:
        raise UiDumpError("failed", "No reading.")

    monkeypatch.setattr(agent_tools, "capture_ui_summary", broken)
    assert desktop_steps.read(ADB, DEVICE, 7)["error"] == "ui_dump_failed"
    adb.displays = [OFF]
    assert desktop_steps.read(ADB, DEVICE, 7)["error"] == "unknown_display"


def test_a_timeout_is_a_step_error(adb, monkeypatch):
    def slow(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired("adb", 10)

    monkeypatch.setattr(tools, "tool_key", slow)
    assert call("key", key="BACK")["error"] == "adb_timeout"


def test_run_steps_runs_a_whole_flow_on_the_display(adb, screen):
    steps = [
        step("log_mark"), step("app_launch", package=PKG), {**step("ui_tap_text", text="OK"), "expect": {"text": "OK"}},
        step("type", text="secret words"), step("app_state", package=PKG), step("pause", duration_ms=1),
    ]
    desktop_steps.check(steps, PKG)
    result = flow.run_steps(steps, desktop_steps.caller(7, PKG), device=DEVICE)
    assert result["status"] == "passed", result
    assert "secret words" not in str(result)
    assert adb.sent == [START, "shell input -d 7 tap 200 230", "shell input -d 7 text secret%swords"]
    assert all(seen["display"] == 7 for seen in screen.seen)


def test_run_steps_fails_the_step_when_the_desktop_closes(adb, screen):
    adb.displays = [ON, OFF]
    steps = [step("key", key="TAB"), step("key", key="ENTER")]
    result = flow.run_steps(steps, desktop_steps.caller(7, PKG), device=DEVICE)
    assert result["status"] == "failed" and result["failed_step"]["index"] == 1
    assert result["failed_step"]["error"]["error"] == "unknown_display"
    assert adb.sent == ["shell input -d 7 keyevent KEYCODE_TAB"]
