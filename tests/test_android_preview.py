"""Synthetic build properties for Android releases, QPRs and previews."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import android_support as android


@pytest.mark.parametrize("api,full", [(37, "37.0"), (33, "")])
def test_release_uses_reported_sdk_even_without_minor_version(api, full):
    report = android.evaluate_capabilities(api, sdk_full=full, codename=" REL ", preview_sdk="0")
    assert report["platform"]["coverage"] == "covered_version"
    assert report["platform"]["build"] == {
        "sdk_full": full or None, "codename": "REL", "preview_sdk": 0, "preview": False,
        "target_api": api, "target_api_basis": "reported_sdk", "warnings": [],
    }
    assert report["warnings"] == []


@pytest.mark.parametrize("number,target", [("3801", 38), ("3723", 37)])
def test_preview_reports_inferred_target_but_preserves_api_37_rules(monkeypatch, number, target):
    values = {
        "ro.build.version.sdk": "37", "ro.build.version.release": "17",
        "ro.product.manufacturer": "Example", "ro.product.model": "Model",
        "ro.build.version.sdk_full": "37.2", "ro.build.version.codename": "DEV",
        "ro.build.version.preview_sdk": number,
    }
    calls = []

    def run(args, timeout):
        assert args[1:5] == ["-s", "SERIAL", "shell", "getprop"]
        calls.append(args[-1])
        return subprocess.CompletedProcess(args, 0, values[args[-1]] + "\n", "")

    monkeypatch.setattr(android, "_run_process", run)
    monkeypatch.setattr(android, "preflight_adb_server", lambda *a: None)
    monkeypatch.setattr(android, "resolve_adb", lambda: Path("mock-adb"))
    monkeypatch.setattr(android, "_probe_scrcpy", lambda: {"available": False})
    result = CliRunner().invoke(android.android_app, ["capabilities", "-s", "SERIAL", "--json"])
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert calls == report["inspection"]["properties_observed"] == list(values)
    platform = report["platform"].copy()
    build = platform.pop("build")
    assert platform == {
        "sdk": 37, "reported_release": "17", "android_version": "17", "codename": "CINNAMON_BUN",
        "release_status": "released", "coverage": "preview_build", "release_major_matches_api": True,
    }
    assert build["preview"] is True and build["codename"] == "DEV"
    assert build["preview_sdk"] == int(number) and build["sdk_full"] == "37.2"
    assert build["target_api"] == target and build["target_api_basis"] == "inferred_from_preview_sdk"
    assert report["capabilities"] == android.evaluate_capabilities(37)["capabilities"]
    warning = " ".join(report["warnings"])
    assert f"Preview build of API {target} (inferred" in warning
    assert "reported SDK level 37" in warning and "unverified" in warning
    text = CliRunner().invoke(android.android_app, ["capabilities", "-s", "SERIAL"])
    assert text.exit_code == 0
    assert f"Android 17 / API 37 (37.2), preview build, target API {target} (inferred)" in text.stdout


@pytest.mark.parametrize("name,number,expected", [(None, None, None), ("DEV", None, True), (None, 1, True)])
def test_no_target_from_minor_sdk_codename_or_legacy_preview_alone(name, number, expected):
    build = android.classify_build(37, "37.2", name, number)
    assert build["preview"] is expected
    assert build["target_api"] is None and build["target_api_basis"] is None


@pytest.mark.parametrize("full,name,number", [
    ("37.2.1", "bad\nname", "-1"), ("38.0", "bad;name", "1" * 5000), (False, 10, True),
])
def test_malformed_hints_warn_without_echoing_or_guessing(full, name, number):
    build = android.classify_build(37, full, name, number)
    assert len(build["warnings"]) == 3 and "bad" not in str(build["warnings"])
    assert all(value is None for key, value in build.items() if key != "warnings")


@pytest.mark.parametrize("sdk,number", [(37, 3901), (37, 3623), ("invalid", 3801)])
def test_implausible_or_missing_base_does_not_produce_a_target(sdk, number):
    build = android.classify_build(sdk, preview_sdk=number)
    assert build["preview"] is True and build["warnings"]
    assert build["target_api"] is None and build["target_api_basis"] is None


@pytest.mark.parametrize("name,number,ignored", [("REL", 3801, "codename"), ("DEV", 0, "preview_sdk")])
def test_conflicting_release_hint_is_discarded(name, number, ignored):
    build = android.classify_build(37, codename=name, preview_sdk=number)
    assert build["preview"] is True and build[ignored] is None and build["warnings"]


def test_optional_properties_can_be_empty_denied_or_time_out(monkeypatch):
    def run(args, timeout):
        if args[-1] == "ro.build.version.preview_sdk":
            raise subprocess.TimeoutExpired(args, timeout)
        if args[-1] == "ro.build.version.codename":
            return subprocess.CompletedProcess(args, 0, "", "Permission denied: private")
        value = {"ro.build.version.sdk": "33", "ro.build.version.release": "13"}.get(args[-1], "")
        return subprocess.CompletedProcess(args, 0, value, "")

    monkeypatch.setattr(android, "_run_process", run)
    monkeypatch.setattr(android, "preflight_adb_server", lambda *a: None)
    monkeypatch.setattr(android, "_probe_scrcpy", lambda: {"available": False})
    report = android.inspect_capabilities("SERIAL", adb_path="mock-adb")
    assert report["inspection"]["properties_observed"] == ["ro.build.version.sdk", "ro.build.version.release"]
    assert report["platform"]["build"]["preview"] is None
    assert len(report["warnings"]) == 2 and "private" not in json.dumps(report)


def test_api_38_preview_is_unverified_for_every_capability():
    report = android.evaluate_capabilities(38, "18", codename="DEV", preview_sdk=3801)
    assert report["platform"]["coverage"] == "preview_build"
    for item in report["capabilities"].values():
        assert item["status"] == "unknown_future_os" and item["version_eligible"] is None
    wifi = report["capabilities"]["adb_wifi_2"]["boundary"]
    assert '"2.0"' in wifi and "adb mdns track-services --proto-text" in wifi
