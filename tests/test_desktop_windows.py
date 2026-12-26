"""`adapt desktop app` opens an app as a window on the open desktop and places it."""
import json

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop_windows as windows
from adapt_adb.cli import app
from adapt_adb.device_state import DetectionError

DISPLAY = 'mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 5, displayGroupId 0, real 2560 x 1440, largest app 2560 x 1440, density 160, x}'
INSETS = "type=statusBars frame=[0,0][2560,28] visible=true\ntype=navigationBars frame=[0,1384][2560,1440] visible=true"
APPS = ["com.android.chrome/com.google.android.apps.chrome.Main", "com.chrome.dev/com.google.android.apps.chrome.Main",
        "com.google.android.youtube/.app.honeycomb.Shell$HomeActivity", "com.google.android.apps.youtube.music/.Music",
        "com.example.notes/.Main"]


def tasks(mode, package="com.google.android.youtube", display=5, group=None):
    return (f"Display #{display} (activities from top to bottom):\n"
            f"  * Task{{3b6 #22 type=standard A=10075:{group or package} U=0 visible=true mode={mode} translucent=false sz=1}}\n"
            f"    * Hist  #0: ActivityRecord{{634 u0 {package}/.Shell$HomeActivity t22}}\n"
            "Display #0 (activities from top to bottom):\n"
            "  * Task{512 #1 type=home U=0 visible=true mode=fullscreen translucent=false sz=1}\n"
            "    * Hist  #0: ActivityRecord{635 u0 com.launcher/.Home t1}")


def test_an_app_is_found_when_its_window_group_has_another_name():
    listing = tasks("freeform", "com.android.settings", group="com.android.settings.root")
    assert windows.find_task(listing, 5, "com.android.settings") == (22, "freeform")
    assert windows.find_task(listing, 5, "com.android.settings.root") is None
    assert windows.find_task(listing, 5, "com.launcher") is None


def test_the_window_is_found_inside_a_desk():
    listing = ("Display #14 (activities from top to bottom):\n  * Task{e88 #6446 name=Desk type=standard U=0 mode=freeform sz=2}\n"
               "    * Task{3d2 #6452 type=standard A=1:com.x U=0 rootTaskId=6446 mode=freeform sz=1}\n"
               "      * Hist  #0: ActivityRecord{156 u0 com.x/com.y.Main t6452}")
    assert windows.find_task(listing, 14, "com.x") == (6452, "freeform")


@pytest.fixture
def desk(monkeypatch):
    state = {"mode": "freeform", "displays": {"a": DISPLAY}, "resize": "placed", "sent": []}

    def shell(serial):
        def ask(command):
            state["sent"].append(command)
            answers = {"dumpsys display": state["displays"][serial], "getprop": state.get("serialno", serial), "cmd package": "\n".join(APPS),
                       "am start": state.get("start", "Starting"), "dumpsys activity": tasks(state["mode"], display=state.get("on", 5)),
                       "dumpsys window": INSETS, "am task": state["resize"]}
            value = next(answer for start, answer in answers.items() if command.startswith(start))
            return {"status": "observed" if value else "failed", "value": value or None}
        return ask

    monkeypatch.setattr(windows, "_shell", shell)
    monkeypatch.setattr(windows, "scan", lambda transport: {"transports": {"adb": {
        "devices": [{"serial": s, "state": "device"} for s in state["displays"]]}}})
    monkeypatch.setattr(windows.time, "sleep", lambda seconds: None)
    return state


def run(*args):
    return CliRunner().invoke(app, ["desktop", "app", *args])


def test_an_app_opens_as_a_window_beside_the_taskbar(desk):
    result = run("youtube", "--place", "left", "--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["window"] and report["bounds"] == [0, 28, 1280, 1384]
    assert "am start --display 5 --windowingMode 5 -n 'com.google.android.youtube/.app.honeycomb.Shell$HomeActivity'" in desk["sent"]
    assert "am task resize 22 0 28 1280 1384 && echo placed" in desk["sent"]


def test_a_running_app_is_never_closed_without_restart(desk):
    desk["mode"] = "fullscreen"
    result = run("youtube")
    assert result.exit_code == 0 and "--restart" in result.stdout and not any("-S" in command for command in desk["sent"])
    run("youtube", "--restart")
    assert any(command.startswith("am start -S ") for command in desk["sent"])


def test_a_refused_placement_is_reported(desk):
    desk["resize"] = ""
    report = json.loads(run("youtube", "--json").stdout)
    assert report["window"] and report["place"] is None and "did not let ADAPT place it" in report["note"]


@pytest.mark.parametrize("change, failure", [
    ({"displays": {"a": "DisplayInfo{\"Built-in Screen\", displayId 0}"}}, "desktop.not_open"),
    ({"displays": {"a": DISPLAY, "b": DISPLAY}}, "device.multiple"),
    ({"on": 9}, "desktop.app_refused"), ({"start": ""}, "desktop.app_refused")])
def test_what_stops_it_is_named(desk, change, failure):
    desk.update(change)
    result = run("youtube", "--json")
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == failure


def test_one_phone_on_cable_and_wifi_counts_once(desk):
    desk.update(displays={"X": DISPLAY, "adb-X._adb-tls-connect._tcp": DISPLAY}, serialno="X")
    assert json.loads(run("youtube", "--json").stdout)["serial"] == "X"


def test_an_unknown_place_is_refused_before_the_phone_is_asked(desk):
    assert run("youtube", "--place", "top").exit_code == 2 and desk["sent"] == []


@pytest.mark.parametrize("wanted, package", [("youtube", "com.google.android.youtube"), ("chrome", "com.android.chrome"),
                                             ("COM.CHROME.DEV", "com.chrome.dev"), ("music", "com.google.android.apps.youtube.music"), ("note", "com.example.notes")])
def test_part_of_a_name_finds_the_app(wanted, package):
    assert windows.match_app(wanted, APPS).startswith(package + "/")


@pytest.mark.parametrize("wanted", ["com", "nothing", "", "';reboot"])
def test_an_unclear_name_opens_nothing(wanted):
    with pytest.raises(DetectionError):
        windows.match_app(wanted, APPS)


def test_the_free_area_follows_the_phone_and_leaves_room_for_a_hiding_taskbar():
    display = {"id": 4, "width": 1920, "height": 1080, "dpi": 160}
    thin = "type=statusBars frame=[0,0][1920,28]\ntype=navigationBars frame=[0,1048][1920,1080]"
    assert windows.work_area(display, thin) == (0, 28, 1920, 1016)
    assert windows.work_area(display, "") == (0, 28, 1920, 1016)
    assert windows.work_area({**display, "dpi": 240}, "") == (0, 42, 1920, 984)
    assert windows.bounds("right", (0, 28, 1920, 1016)) == (960, 28, 1920, 1016)
    assert windows.bounds("center", (0, 28, 1920, 1016)) == (320, 126, 1600, 918)
