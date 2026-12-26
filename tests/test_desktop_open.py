"""`adapt desktop open` opens exactly one fitting device, at a size that suits the screen."""
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop, desktop_open, mirror
from adapt_adb.cli import app


def phone(name, one_ui="90000", api="37", *, model="SM-X1", unique=None, maker="samsung"):
    return {"ro.product.manufacturer": maker, "ro.build.version.oneui": one_ui, "ro.build.version.sdk": api,
            "ro.product.model": model, "device_name": name, "ro.serialno": unique or name,
            "enable_freeform_support": "0", desktop_open.FREEFORM: "false", "policy": "  showing=false"}


@pytest.fixture
def host(monkeypatch):
    phones, launched = {}, []
    monkeypatch.setattr(desktop_open, "scan", lambda transport: {"transports": {"adb": {
        "status": "observed", "devices": [{"serial": s, "state": p.get("state", "device")} for s, p in phones.items()]}}})
    monkeypatch.setattr(desktop, "_adb", lambda serial: Path("chosen-adb"))
    monkeypatch.setattr(desktop_open, "probe", lambda args: {"status": "observed", "value": phones[args[2]].get(args[-1], "")})
    monkeypatch.setattr(mirror, "_client", lambda explicit: (Path("chosen-scrcpy"), "5.1.0"))
    monkeypatch.setattr(mirror, "launch", lambda argv, adb: launched.append(argv) or 101)
    monkeypatch.setattr(desktop_open, "_screen_pixels", lambda: (3840, 2160))
    monkeypatch.setattr(desktop_open.desktop_drops, "prepare", lambda phone: "/drops")
    monkeypatch.setattr(desktop_open.desktop_drops, "start", lambda serial, pid, folder: launched.append(("drops", serial, pid, folder)))
    monkeypatch.setattr(desktop_open.shelf, "start", lambda serial, pid: launched.append(("shelf", serial, pid)) or True)
    return phones, launched


def run(*args):
    return CliRunner().invoke(app, ["desktop", "open", *args])


def test_dex_open_only_considers_samsung_devices(host):
    phones, launched = host
    phones.update({"p": {**phone("Pixel", "", maker="Google"), desktop_open.FREEFORM: "true"}, "a": phone("Tab")})
    assert run().exit_code == 2 and launched == []
    result = CliRunner().invoke(app, ["dex", "open"])
    assert result.exit_code == 0 and launched[0][2] == "a"


@pytest.mark.parametrize("version, flag", [("5.1.0", False), ("5.2.0", True), ("6.0.0", True)])
def test_newer_scrcpy_is_asked_for_the_desktop(host, monkeypatch, version, flag):
    phones, launched = host
    phones["a"] = phone("Tab")
    monkeypatch.setattr(mirror, "_client", lambda explicit: (Path("chosen-scrcpy"), version))
    assert run().exit_code == 0 and ("--vd-desktop-mode" in launched[0]) is flag


@pytest.mark.parametrize("version, tab, pixel", [("3.0.0", 2, 2), ("3.1.0", 0, 2), ("5.1.0", 0, 0)])
def test_old_scrcpy_is_refused(host, monkeypatch, version, tab, pixel):
    phones, _ = host
    phones.update({"p": {**phone("Pixel", "", maker="Google"), desktop_open.FREEFORM: "true"}, "a": phone("Tab")})
    monkeypatch.setattr(mirror, "_client", lambda explicit: (Path("chosen-scrcpy"), version))
    assert (run("tab").exit_code, run("pixel").exit_code) == (tab, pixel)


def test_a_locked_phone_is_named_and_not_opened(host):
    phones, launched = host
    phones["a"] = {**phone("Tab"), "policy": "KeyguardServiceDelegate\n  showing=true\n  inputRestricted=true"}
    result = run("--json")
    assert result.exit_code == 2 and launched == [] and "locked" in json.loads(result.stdout)["error"]


def test_the_only_fitting_device_opens_with_sound_and_a_desktop_mouse(host):
    phones, launched = host
    phones.update({"new": phone("Tab"), "old": phone("Fold", "50100", "33"), "pixel": phone("Pixel", "", "37", maker="Google")})
    result = run("--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["status"] == "open" and report["size"] == "2560x1440"
    assert launched[0][1:3] == ["-s", "new"] and "--new-display=2560x1440/160" in launched[0]
    assert "--no-audio" not in launched[0] and desktop.MOUSE_BINDING in launched[0]
    assert not any(arg.startswith("--start-app") for arg in launched[0])


def test_dropped_files_get_their_own_folder_and_a_helper(host, monkeypatch):
    phones, launched = host
    phones["a"] = phone("Tab")
    assert run().exit_code == 0 and launched[1:] == [("drops", "a", 101, "/drops"), ("shelf", "a", 101)]
    assert "--push-target=/drops/" in launched[0]
    launched.clear()
    monkeypatch.setattr(desktop_open.desktop_drops, "prepare", lambda phone: None)
    result = run("--no-shelf")
    assert result.exit_code == 0 and len(launched) == 1 and "are refused" in result.stdout
    assert f"--push-target={desktop_open.desktop_drops.NOWHERE}/" in launched[0]


def test_several_fitting_devices_are_listed_and_none_is_opened(host):
    phones, launched = host
    phones.update({"a": phone("My Tab"), "b": phone("My Phone")})
    result = run()
    assert result.exit_code == 2 and launched == []
    assert "My Tab" in result.stderr and "My Phone" in result.stderr


@pytest.mark.parametrize("wanted, serial", [("tab-s8", "a"), ("S25", "b"), ("sm-s9", "b")])
def test_part_of_a_name_or_model_picks_the_device(host, wanted, serial):
    phones, launched = host
    phones.update({"a": phone("Tab S8", model="SM-X700"), "b": phone("S25 Ultra", model="SM-S938U1")})
    assert run(wanted).exit_code == 0 and launched[0][2] == serial


@pytest.mark.parametrize("wanted", ["nothing", "--", "!!"])
def test_a_name_that_matches_nothing_opens_nothing(host, wanted):
    phones, launched = host
    phones["a"] = phone("Tab")
    result = run("--", wanted)
    assert result.exit_code == 2 and launched == [] and "No connected Samsung or Pixel device" in result.stderr


def test_one_device_on_cable_and_wifi_counts_once_and_uses_the_cable(host):
    phones, launched = host
    phones.update({"adb-X._adb-tls-connect._tcp": phone("Tab", unique="X"), "X": phone("Tab", unique="X")})
    assert run().exit_code == 0 and launched[0][2] == "X"


@pytest.mark.parametrize("one_ui, api", [("50100", "33"), ("70000", "35"), ("", "36"), ("90000", "99")])
def test_an_unsupported_version_is_refused_with_the_wireless_way(host, one_ui, api):
    phones, launched = host
    phones["a"] = phone("Fold", one_ui, api)
    result = run("--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 2 and launched == [] and report["failure"]["id"] == "desktop.open_unsupported"
    assert "wireless DeX" in report["error"]


def test_a_pixel_opens_androids_own_desktop_when_the_option_is_on(host):
    phones, launched = host
    phones["p"] = {**phone("Pixel", "", maker="Google"), desktop_open.FREEFORM: "true"}
    report = json.loads(run("--json").stdout)
    assert report["status"] == "open" and report["system"] == "Android API 37"
    assert launched[0][launched[0].index("--window-title") + 1] == "ADAPT Desktop - Pixel"


@pytest.mark.parametrize("option, api", [("0", "37"), ("null", "37"), ("1", "35")])
def test_a_pixel_that_is_not_ready_says_what_it_needs(host, option, api):
    phones, launched = host
    phones["p"] = {**phone("Pixel", "", api, maker="Google"), "enable_freeform_support": option}
    result = run()
    assert result.exit_code == 2 and launched == [] and "Developer options" in result.stderr


def test_android_16_gets_a_basic_desktop_and_says_how_to_open_windows(host):
    phones, launched = host
    phones["p"] = {**phone("Pixel", "", "36", maker="Google"), "enable_freeform_support": "1"}
    report = json.loads(run("--json").stdout)
    assert launched and report["desktop"] == "basic" and "adapt desktop app" in report["note"]


def test_no_samsung_device_and_locked_out_devices(host):
    phones, launched = host
    phones.update({"p": phone("Pixel", "", maker="Google"), "u": {**phone("Tab"), "state": "unauthorized"}})
    assert run().exit_code == 2 and launched == []


def test_a_serial_limits_the_choice(host):
    phones, launched = host
    phones.update({"a": phone("One"), "b": phone("Two")})
    assert run("-s", "b").exit_code == 0 and launched[0][2] == "b"


def test_dry_run_opens_nothing(host):
    phones, launched = host
    phones["a"] = phone("Tab")
    result = run("--dry-run", "--no-sound", "--fullscreen", "--size", "4k", "--json")
    report = json.loads(result.stdout)
    assert launched == [] and report["status"] == "preview" and report["dpi"] == 240
    assert {"--no-audio", "--fullscreen", "--new-display=3840x2160/240"} <= set(report["argv"])


@pytest.mark.parametrize("serial, size, rate", [
    ("USB1", "1440p", 24), ("USB1", "4k", 40), ("adb-X._adb-tls-connect._tcp", "1440p", 16), ("192.0.2.1:5555", "4k", 24)])
def test_the_picture_gets_enough_data_for_its_size_and_connection(host, serial, size, rate):
    phones, launched = host
    phones[serial] = phone("Tab")
    assert run("--size", size).exit_code == 0
    assert f"--video-bit-rate={rate}M" in launched[0] and "--video-codec=h265" in launched[0]


def test_a_bad_size_is_refused_before_any_device_is_asked(host, monkeypatch):
    monkeypatch.setattr(desktop_open, "scan", lambda transport: pytest.fail("Unexpected device access"))
    assert run("--size", "9000x1").exit_code == 2


@pytest.mark.parametrize("screen, expected", [
    ((3840, 2160), "2560x1440"), ((2560, 1440), "2560x1440"), ((1920, 1080), "1920x1080"), ((3200, 2000), "2560x1600"),
    ((3440, 1440), "2560x1072"), ((1080, 1920), "1080x1920"), ((1366, 768), "1360x768"), ((640, 480), "1920x1080"),
    (None, "2560x1440")])
def test_the_size_keeps_the_screens_shape(screen, expected):
    assert desktop_open.fit_size(screen) == expected
    width, height = map(int, expected.split("x"))
    assert 320 <= min(width, height) and max(width, height) <= 4096


def test_the_window_title_holds_no_control_characters(host):
    phones, launched = host
    phones["a"] = phone("Tab\x1b[31m\nX")
    assert run().exit_code == 0
    assert launched[0][launched[0].index("--window-title") + 1].isprintable()
