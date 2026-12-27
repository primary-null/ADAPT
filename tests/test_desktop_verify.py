"""`adapt desktop verify` measures an app's window on the open desktop and changes nothing."""
import json
import subprocess

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop_verify as check
from adapt_adb import desktop_windows as windows
from adapt_adb.cli import app
from adapt_adb.safety import ForbiddenArgv

APP = "com.example.app"
DISPLAY = 'mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 5, displayGroupId 0, real 1920 x 1080, largest app 1920 x 1080, density 160, x}'
APPS = f"{APP}/.Main\ncom.example.other/.Main"
LEFT = (0, 28, 960, 1024)


def rect(value):
    return "Rect({}, {} - {}, {})".format(*value)


def task(number=22, bounds=LEFT, *, package=APP, mode="freeform", content=None, user=0, visible="true"):
    """One task inside a desk, with one activity for each rectangle in `content`."""
    lines = [f"    * Task{{3b6 #{number} type=standard A=10075:{package}.root U={user} rootTaskId=9 visible={visible} mode={mode} translucent=false sz=1}}"]
    if bounds:
        lines += [f"      mBounds={rect(bounds)}", f"      mLastNonFullscreenBounds={rect(bounds)}"]
    for index, part in enumerate(content or [bounds or (0, 0, 1920, 1080)]):
        if content:
            lines.append(f"        mBounds={rect(part)}")
        lines += [f"        * Hist  #0: ActivityRecord{{63{index} u{user} {package}/.Main{index} t{number}}}",
                  "            mGlobalConfig={1.0 408dpi winConfig={ mBounds=Rect(0, 0 - 1344, 2992) mAppBounds=null}",
                  f"          CurrentConfiguration={{1.0 160dpi winConfig={{ mBounds={rect(part)} mAppBounds=null}}"]
    return "\n".join(lines)


def activities(*desk, phone=(), display=5):
    """The phone lists every task again at the end, without activities."""
    text = "\n".join([f"Display #{display} (activities from top to bottom):",
                      "  * Task{e88 #9 name=Desk type=standard U=0 visible=true mode=freeform translucent=true sz=2}", *desk,
                      "Display #0 (activities from top to bottom):",
                      "  * Task{512 #1 type=home U=0 visible=true mode=fullscreen translucent=false sz=1}",
                      "    * Hist  #0: ActivityRecord{635 u0 com.example.home/.Home t1}", *phone])
    again = "\n".join("    " + line for line in text.splitlines() if "* Task{" in line)
    return f"{text}\n  ResumedActivity: ActivityRecord{{630 u0 {APP}/.Main0 t22}}\n{again}\n      mBounds=Rect(1, 1 - 2, 2)"


def displays(focus=f"Window{{f28 u0 {APP}/{APP}.Main0}}", top=None, display=5):
    return f"""  Display: mDisplayId=0 (organized)
    init=1344x2992 480dpi cur=1344x2992 app=1344x2992
  mCurrentFocus=null
  mFocusedApp=ActivityRecord{{635 u0 com.example.home/.Home t1}}
        InsetsSource id=1 type=navigationBars frame=[0,2931][1344,2992] visible=true flags= sideHint=BOTTOM
        InsetsSource id=2 type=statusBars frame=[0,0][1344,151] visible=true flags= sideHint=TOP
  Display: mDisplayId={display} (organized)
    init=1920x1080 160dpi cur=1920x1080 app=1920x1080
  mCurrentFocus={focus}
  mFocusedApp=ActivityRecord{{630 u0 {APP}/.Main0 t22}}
        InsetsSource id=3 type=navigationBars frame=[0,1024][1920,1080] visible=true flags= sideHint=BOTTOM
        InsetsSource id=4 type=statusBars frame=[0,0][1920,28] visible=true flags= sideHint=TOP
""" + (f"  mTopFocusedDisplayId={top}\n" if top is not None else "")


@pytest.fixture
def desk(monkeypatch):
    state = {"displays": {"a": DISPLAY}, "activities": [activities(task())], "windows": displays(top=5), "apps": APPS, "status": {}, "sent": []}

    def shell(serial):
        def ask(command):
            state["sent"].append(command)
            if command == windows.ACTIVITIES:
                value = state["activities"].pop(0) if len(state["activities"]) > 1 else state["activities"][0]
            elif command == windows.WINDOWS:
                value = state["windows"]
            elif command.startswith("dumpsys display"):
                value = state["displays"][serial]
            else:
                value = {"getprop": serial, "cmd": state["apps"]}[command.split()[0]]
            status = state["status"].get(command, "observed" if value else "missing")
            return {"status": status, "value": value if status == "observed" else None}
        return ask

    monkeypatch.setattr(windows, "_shell", shell)
    monkeypatch.setattr(windows, "scan", lambda transport: {"transports": {"adb": {
        "devices": [{"serial": s, "state": "device"} for s in state["displays"]]}}})
    monkeypatch.setattr(windows.time, "sleep", lambda seconds: None)
    return state


def run(*args):
    result = CliRunner().invoke(app, ["desktop", "verify", APP, *args, "--json"])
    return result.exit_code, json.loads(result.stdout)


def test_a_window_in_its_place_is_matched(desk):
    code, report = run("--place", "left")
    assert code == 0 and report["status"] == "matched"
    assert report["bounds"] == report["requested_bounds"] == [0, 28, 960, 1024] and report["bounds_source"] == "task"
    assert (report["app_display"], report["task"], report["user"], report["window_mode"]) == (5, 22, 0, "freeform")
    assert report["desktop"] == {"id": 5, "width": 1920, "height": 1080, "dpi": 160} and report["size_dp"] == [960, 996]
    assert report["inside_display"] is True and report["covers_status_bar"] is False and report["covers_taskbar"] is False
    assert report["focus"] == {"focused_display": 5, "display_window": "app", "display_app": "app", "app_has_focus": True}


def test_without_a_place_the_window_is_only_measured(desk):
    desk["activities"] = [activities(task(bounds=(-10, 10, 500, 1060)))]
    code, report = run()
    assert code == 0 and report["status"] == "measured" and report["requested_bounds"] is None
    assert report["inside_display"] is False and report["covers_status_bar"] and report["covers_taskbar"]


@pytest.mark.parametrize("place, bounds, status", [
    ("left", (2, 30, 958, 1022), "matched"), ("left", (0, 28, 1200, 1024), "clamped"),
    ("right", (960, 28, 1920, 1024), "matched"), ("right", (720, 28, 1920, 1024), "clamped"),
    ("center", (220, 128, 1700, 924), "clamped"), ("left", (300, 200, 1260, 1196), "elsewhere"),
    # The size of another place is that place, not a size Android chose.
    ("right", (0, 28, 1920, 1024), "elsewhere"), ("full", LEFT, "elsewhere")])
def test_the_measured_window_is_compared_with_the_place(desk, place, bounds, status):
    desk["activities"] = [activities(task(bounds=bounds))]
    code, report = run("--place", place)
    assert report["status"] == status and code == (0 if status == "matched" else 2) and report["bounds"] == list(bounds)
    assert ("failure" in report) is (status != "matched")


def test_a_clamped_window_shows_both_numbers_to_a_person(desk):
    desk["activities"] = [activities(task(bounds=(0, 28, 1200, 1024)))]
    result = CliRunner().invoke(app, ["desktop", "verify", "example.app", "--place", "left"])
    assert result.exit_code == 2 and "Requested: 960 x 996 at 0, 28 (left)" in result.stdout
    assert "Measured: 1200 x 996 at 0, 28 (1200 x 996 dp)" in result.stdout


def test_a_full_screen_app_has_the_size_of_the_display(desk):
    # Bounds left over from an earlier window don't apply to a full-screen task.
    for old in (None, LEFT):
        desk["activities"] = [activities(task(bounds=old, mode="fullscreen", content=[(0, 0, 1920, 1080)]))]
        code, report = run("--place", "left")
        assert code == 2 and report["status"] == "fullscreen" and report["bounds"] == [0, 0, 1920, 1080]
        assert report["bounds_source"] == "display" and "size of the display" in report["note"]
        assert report["failure"]["id"] == "desktop.place_mismatch"


def test_two_activities_side_by_side_count_as_their_task(desk):
    desk["activities"] = [activities(task(content=[(349, 28, 960, 1024), (0, 28, 349, 1024)]))]
    code, report = run("--place", "left")
    assert code == 0 and report["bounds"] == list(LEFT) == report["content_bounds"]


def test_an_app_larger_than_its_task_is_never_a_match(desk):
    desk["activities"] = [activities(task(content=[(0, 28, 1200, 1024)]))]
    code, report = run("--place", "left")
    assert code == 2 and report["status"] == "clamped"
    assert report["bounds"] == [0, 28, 1200, 1024] and report["bounds_source"] == "activity"


def test_an_app_partly_outside_its_task_has_no_known_place(desk):
    desk["activities"] = [activities(task(content=[(300, 28, 1200, 1024)]))]
    code, report = run("--place", "left")
    assert code == 2 and report["status"] == "unknown" and "two sizes" in report["note"]
    assert report["failure"]["id"] == "desktop.window_unknown" and report["size_dp"] is None


@pytest.mark.parametrize("place", [(), ("--place", "left")])
def test_an_app_on_the_phones_own_screen_is_named(desk, place):
    desk["activities"] = [activities(phone=[task(mode="fullscreen", bounds=None)])]
    code, report = run(*place)
    assert code == 2 and report["status"] == "wrong_display" and report["app_display"] == 0 and report["bounds"] is None
    assert report["note"] == f"{APP} is open on the phone's own screen, not on the desktop."
    assert report["failure"]["id"] == "desktop.app_other_display"


def test_an_app_on_a_third_display_is_named(desk):
    desk["activities"] = [activities() + "\n" + activities(task(), display=7)]
    assert "is open on display 7, not on the desktop" in run()[1]["note"]


def test_a_moving_window_is_unsettled(desk):
    desk["activities"] = [activities(task()), activities(task(bounds=(40, 28, 1000, 1024)))]
    code, report = run("--place", "left")
    assert code == 2 and report["status"] == "unsettled" and report["bounds"] is None
    assert report["failure"]["id"] == "desktop.window_unsettled"


def test_the_top_one_of_two_windows_is_measured(desk):
    desk["activities"] = [activities(task(30, (960, 28, 1920, 1024)), task(22))]
    code, report = run("--place", "right")
    assert code == 0 and report["task"] == 30 and report["other_windows"] == 1 and "another window on the desktop" in report["note"]


def test_a_missing_focus_line_leaves_the_answer_unknown(desk):
    desk["windows"] = displays()
    code, report = run("--place", "left")
    assert code == 0 and report["focus"] == {"focused_display": None, "display_window": "app", "display_app": "app", "app_has_focus": None}
    assert "does not say which display has the keyboard" in report["note"]


@pytest.mark.parametrize("focus, top, owner, has", [
    ("Window{f28 u0 com.example.other/com.example.other.Main}", None, "other", False), ("null", 5, "none", False),
    (f"Window{{f28 u10 {APP}/{APP}.Main0}}", 5, "other", False), ("Window{f28 u0 PopupWindow:ab12}", 5, "unknown", None),
    (f"Window{{f28 u0 {APP}/{APP}.Main0}}", 0, "app", False)])
def test_the_focus_is_read_without_naming_another_app(desk, focus, top, owner, has):
    desk["windows"] = displays(focus, top)
    report = run()[1]
    assert report["focus"]["display_window"] == owner and report["focus"]["app_has_focus"] is has
    assert "com.example.other" not in json.dumps(report)


@pytest.mark.parametrize("dump, status, failure", [
    ("garbage", None, "desktop.window_unknown"), (activities(task(), display=6), None, "desktop.window_unknown"),
    (activities(task(bounds=None)), None, "desktop.window_unknown"),
    ("x", "denied", "device.command_denied"), ("x", "timeout", "device.unanswered"), ("x", "malformed", "desktop.window_unknown")])
def test_an_unreadable_window_list_is_unknown(desk, dump, status, failure):
    desk["activities"] = [dump]
    if status:
        desk["status"] = {windows.ACTIVITIES: status}
    code, report = run("--place", "left")
    assert code == 2 and report["status"] == "unknown" and report["bounds"] is None and report["failure"]["id"] == failure


def test_a_place_is_unknown_when_the_desktop_is_not_described(desk):
    desk["windows"] = "garbage"
    code, report = run("--place", "left")
    assert code == 2 and report["status"] == "unknown" and report["requested_bounds"] is None
    code, report = run()
    assert code == 0 and report["covers_taskbar"] is None and report["focus"]["app_has_focus"] is None


@pytest.mark.parametrize("change, failure", [
    ({"displays": {"a": "DisplayInfo{\"Built-in Screen\", displayId 0}"}}, "desktop.not_open"),
    ({"displays": {"a": DISPLAY, "b": DISPLAY}}, "device.multiple"),
    ({"activities": [activities()]}, "desktop.app_not_open"), ({"apps": "com.example.other/.Main"}, "desktop.app_not_found"),
    ({"apps": ""}, "desktop.window_unknown")])
def test_what_stops_it_is_named(desk, change, failure):
    desk.update(change)
    code, report = run()
    assert code == 2 and report["status"] == "refused" and report["failure"]["id"] == failure


def test_only_reads_are_sent(desk):
    desk["displays"] = {"a": DISPLAY, "b": DISPLAY}
    run("-s", "a", "--place", "left")
    assert desk["sent"] == ["dumpsys display | grep 'DisplayInfo{\"scrcpy\"'", "getprop ro.serialno",
                            "cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER",
                            windows.ACTIVITIES, windows.ACTIVITIES, windows.WINDOWS]


def test_an_unknown_place_is_refused_before_the_phone_is_asked(desk):
    assert run("--place", "top")[0] == 2 and desk["sent"] == []


@pytest.mark.parametrize("change, status", [
    ({}, "observed"), ({"stdout": b""}, "missing"), ({"returncode": 1}, "failed"),
    ({"stdout": b"Permission Denial: can't dump"}, "denied"), ({"stdout": b"x" * (windows.MAX_DUMP_BYTES + 1)}, "malformed")])
def test_a_dump_is_bounded_and_can_hold_any_script(monkeypatch, change, status):
    answer = {"returncode": 0, "stdout": "Display #5 label=日本語\x81".encode(), "stderr": b"", **change}
    monkeypatch.setattr(windows.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, **answer))
    assert windows._dump(["tool", "-s", "SERIAL", "shell", windows.WINDOWS])["status"] == status


def test_a_dump_passes_the_safety_check():
    with pytest.raises(ForbiddenArgv):
        windows._dump(["tool", "-s", "SERIAL", "shell", windows.WINDOWS + "; reboot"])


def test_a_hidden_bar_is_not_covered():
    hidden = "  InsetsSource id=3 type=navigationBars frame=[0,1024][1920,1080] visible=false flags="
    assert check.covers((0, 0, 1920, 1080), hidden, "navigationBars") is False
    assert check.covers((0, 0, 1920, 1080), hidden, "statusBars") is None
