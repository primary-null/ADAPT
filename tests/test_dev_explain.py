"""Read-only per-entry Developer Options reports through the CLI and fake shell."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import dev_catalog, dev_explain, dev_options
from tests.fake_device import FakeDevice


@pytest.fixture
def phone(monkeypatch):
    monkeypatch.setattr(dev_options, "preflight_adb_server", lambda *args: None)
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
    device = FakeDevice(user=12)

    def read(args, timeout):
        if args[-1] == "com.android.role.notes.enabled":
            assert args[3:] == ["shell", "cmd", "overlay", "list", "--user", "12", "com.android.role.notes.enabled"]
            return subprocess.CompletedProcess(args, 0, "[x] com.android.role.notes.enabled\n", "")
        if args[-1] == "show_key_presses":
            raise subprocess.TimeoutExpired(args, timeout)
        return device(args, timeout)

    monkeypatch.setattr(dev_options, "_run_process", read)
    return device


def run(*args):
    return CliRunner().invoke(dev_options.dev_options_app, ["explain-device", "-s", "SERIAL1", *args])


def test_each_state_with_current_user_scope_and_no_writes(phone):
    phone.put("system", "show_touches", "1", user=12)
    phone.put("system", "touchpad_visualizer", "7", user=12)
    phone.put("system", "touchpad_visualizer", "0", user=0)
    phone.put("secure", "show_first_crash_dialog_dev_option", "1", user=12)
    phone.put("global", "cached_apps_freezer", "   ")
    phone.put("global", "transition_animation_scale", "bad output\nsecond line")
    phone.fail = lambda argv: "Permission denied for com.example.private" if argv[-1] == "debug.layout" else None
    result = run("--json")
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["schema_version"] == 1 and report["status"] == "reported"
    assert report["android_user"] == 12
    rows = {entry["id"]: entry for entry in report["entries"]}
    expected = {
        "aosp.show_taps": "set",
        "aosp.pointer_location": "not_set",
        "aosp.cached_apps_freezer": "empty",
        "aosp.show_layout_bounds": "denied",
        "aosp.transition_animation_scale": "unreadable",
        "aosp.show_key_presses": "timed_out",
        "aosp.background_process_limit": "not_readable",
    }
    assert {id: rows[id]["state"] for id in expected} == expected
    assert all(report["counts"][state] > 0 for state in dev_explain.STATES)
    assert sum(report["counts"].values()) == len(rows)
    assert rows["aosp.pointer_location"]["reason"] == "The phone uses its default for this setting."
    assert rows["aosp.background_process_limit"]["reason"]
    assert rows["aosp.touchpad_visualizer"]["value"] == "7"
    assert rows["aosp.show_first_crash_dialog"]["value"] == "1"
    assert rows["aosp.force_enable_notes_role"]["value"] == "enabled"
    assert rows["aosp.show_taps"]["change"] == "profile" and "touches" in rows["aosp.show_taps"]["profiles"]
    assert rows["aosp.touchpad_visualizer"]["change"] == "phone_only"
    assert rows["aosp.oem_unlock"]["change"] == "never"
    assert "com.example.private" not in result.stdout
    assert not phone.writes()


def test_preview_uses_reported_api_and_detected_maker(phone):
    phone.props.update({
        "ro.product.manufacturer": "Google", "ro.product.brand": "google",
        "ro.build.version.codename": "ExamplePreview", "ro.build.version.preview_sdk": "3701",
    })
    report = json.loads(run("--json").stdout)
    ids = {entry["id"] for entry in report["entries"]}
    assert report["preview"] is True and report["preview_target_api"] == 37
    assert report["api_level"] == 36 and report["oem"] == "pixel"
    assert "aosp.webapp_minter" not in ids and "pixel.connected_display_desktop" in ids
    assert ids == {entry["id"] for entry in dev_catalog.plan_reads(36, "pixel", 12)}

    phone.props.update({"ro.build.version.sdk": "37", "ro.product.manufacturer": "Samsung", "ro.product.brand": "samsung"})
    report = json.loads(run("--json").stdout)
    ids = {entry["id"] for entry in report["entries"]}
    assert report["api_level"] == 37 and report["oem"] == "samsung"
    assert "samsung.more_settings" in ids and "aosp.webapp_minter" in ids
    assert "pixel.connected_display_desktop" not in ids


def test_private_values_stay_out_of_both_formats(phone):
    phone.put("global", "debug_app", "com.example.private")
    phone.put("global", "wait_for_debugger", "1")
    phone.put("secure", "custom_bugreport_handler_app", "com.example.handler", user=12)
    phone.put("secure", "sysui_qs_tiles", "wifi,custom(com.example.tile/.Tile)", user=12)
    phone.put("global", "updatable_driver_production_opt_in_apps", "com.example.driver")
    phone.props["ro.product.model"] = "Private phone"
    report = run("--json")
    rows = {entry["id"]: entry for entry in json.loads(report.stdout)["entries"]}
    for id in ("aosp.debug_app", "aosp.bug_report_handler", "aosp.qs_developer_tiles", "aosp.graphics_driver_preferences"):
        assert rows[id]["state"] == "set" and rows[id]["value"] is None and rows[id]["hidden"]
    text = run()
    assert f"{rows['aosp.debug_app']['label']} | set (hidden)" in text.stdout
    for result in (report, text):
        assert "com.example." not in result.stdout
        assert phone.fingerprint not in result.stdout and "Private phone" not in result.stdout


def test_section_filter_matches_case_insensitively_and_skips_other_reads(phone):
    phone.put("system", "show_touches", "1", user=12)
    result = run("--section", "iNpUt")
    assert result.exit_code == 0
    assert "\nInput\n" in result.stdout and "Show taps | set (1)" in result.stdout
    assert result.stdout.splitlines()[-1].split()[1] == "entries"
    assert "Drawing" not in result.stdout
    assert not any(call[-1] == "debug.layout" for call in phone.calls)
    empty = json.loads(run("--section", "unmatched section", "--json").stdout)
    assert not empty["entries"] and sum(empty["counts"].values()) == 0


def test_legacy_profile_follows_its_api_gate(phone):
    phone.props["ro.build.version.sdk"] = "38"
    report = json.loads(run("--section", "Window management", "--json").stdout)
    row = next(entry for entry in report["entries"] if entry["id"] == "aosp.enable_freeform_support")
    assert row["change"] == "phone_only" and row["profiles"] == []


def test_literal_null_in_a_property_and_display_presets_are_values(phone):
    phone.props["persist.bluetooth.btsnooplogmode"] = "null"
    phone.put("global", "overlay_display_devices", "1280x720/160,secure;1920x1080/240")
    report = json.loads(run("--json").stdout)
    rows = {entry["id"]: entry for entry in report["entries"]}
    assert rows["aosp.bt_hci_snoop_log"]["value"] == "null"
    assert rows["aosp.simulate_secondary_displays"]["value"] == "1280x720/160,secure;1920x1080/240"


def test_keeps_the_first_read_when_a_second_source_is_unavailable(phone, monkeypatch):
    phone.put("global", "zen_mode", "0")
    fixture = {
        "entries": [{
            "id": "adb.example", "layer": "adb_control", "min_api": 29, "max_api": None,
            "ui_name": "Illustrative option", "section": "Section", "value_type": "int",
            "automated_by": [], "automation": "guidance_only",
            "read_cmd": "settings get global zen_mode ; cmd example list",
        }]
    }
    monkeypatch.setattr(dev_catalog, "load_catalog", lambda: fixture)
    row, = json.loads(run("--json").stdout)["entries"]
    assert row["state"] == "not_readable"
    first, second = row["components"]
    assert first["state"] == "set" and first["value"] == "0"
    assert first["source"] == "settings get global zen_mode"
    assert second["state"] == "not_readable"
    assert ["shell", "settings", "get", "global", "zen_mode"] in phone.calls


def test_budget_expiration_skips_catalog_commands(phone, monkeypatch):
    now = 0
    read = dev_options._run_process

    def delayed(args, timeout):
        nonlocal now
        result = read(args, timeout)
        if args[-1] == "show_touches":
            now += dev_options.CATALOG_READ_SECONDS
        return result

    monkeypatch.setattr(dev_explain.time, "monotonic", lambda: now)
    monkeypatch.setattr(dev_options, "_run_process", delayed)
    result = run("--section", "Input", "--json")
    rows = {entry["id"]: entry for entry in json.loads(result.stdout)["entries"]}
    assert rows["aosp.pointer_location"]["state"] == "timed_out"
    assert rows["aosp.pointer_location"]["reason"] == "The read budget ran out."
    assert not any(call[-1] == "pointer_location" for call in phone.calls)


def test_missing_reported_api_has_failure_guidance(phone):
    phone.props["ro.build.version.sdk"] = ""
    result = run("--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["failure"]["id"] == "devopts.explain_api_unavailable"
    assert not any(call[1] == "settings" for call in phone.calls)


@pytest.mark.parametrize(("value_type", "text", "state"), [
    ("float", "Infinity", "set"), ("int 0/1 plus boolean string", "false", "set"),
    ("int", "false", "unreadable"), ("float", "private words", "unreadable"),
])
def test_values_android_writes_as_words(value_type, text, state):
    result = dev_explain._value(["settings", "get", "system", "some_key"], text, value_type)
    assert result["state"] == state
    assert result["value"] == (text if state == "set" else None)
