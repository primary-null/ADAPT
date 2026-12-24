"""`adapt mirror` previews first, targets one exact device and reports an early scrcpy exit."""
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import desktop, mirror
from adapt_adb.cli import app


class Child:
    pid = 101

    def __init__(self, code=None):
        self.code = code

    def wait(self, timeout):
        if self.code is None:
            raise subprocess.TimeoutExpired("scrcpy", timeout)
        return self.code


@pytest.fixture
def device(monkeypatch):
    values = {"ro.build.version.sdk": "34", "ro.product.model": "Test Watch",
              "ro.build.characteristics": "nosdcard,watch", "--version": "scrcpy 5.1 <https://example.com>"}
    calls = []
    monkeypatch.setattr(desktop, "resolve_adb", lambda: Path("chosen-adb"))
    monkeypatch.setattr(desktop, "preflight_adb_server", lambda *a: None)
    monkeypatch.setattr(mirror, "resolve_scrcpy", lambda explicit: Path(explicit or "chosen-scrcpy"))

    def probe(args):
        value = values[args[-1]]
        return {"status": "observed" if value is not None else "timeout", "value": value}

    def popen(args, **kwargs):
        calls.append((args, kwargs))
        kwargs["stderr"].write(values.get("stderr", b""))
        return Child(values.get("exit"))

    monkeypatch.setattr(mirror, "probe", probe)
    monkeypatch.setattr(mirror.subprocess, "Popen", popen)
    return values, calls


def run(*args):
    return CliRunner().invoke(app, ["mirror", "-s", "exact target", *args])


def title(calls):
    args = calls[0][0]
    return args[args.index("--window-title") + 1]


def test_preview_starts_nothing_and_keeps_json_clean(device):
    result = run("--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and result.stderr == "" and device[1] == []
    assert report["status"] == "preview" and report["form_factor"] == "watch"


def test_yes_starts_one_window_for_the_exact_target(device):
    result = run("--yes", "--view-only", "--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 0
    assert report["status"] == "mirroring" and report["stream_health"] == "not_verified" and report["control"] is False
    (args, kwargs), = device[1]
    assert args[:3] == ["chosen-scrcpy", "-s", "exact target"] and "--no-control" in args
    assert title(device[1]) == "ADAPT Mirror - Test Watch"
    assert kwargs["env"]["ADB"] == "chosen-adb"


def test_control_is_on_by_default(device):
    assert run("--yes").exit_code == 0
    assert "--no-control" not in device[1][0][0]


def test_early_exit_is_a_failure_with_only_error_lines(device):
    device[0].update(exit=1, stderr=b"INFO: other-device 192.0.2.7\nERROR: Could not\x1b[31m open video\n")
    result = run("--yes", "--json")
    report = json.loads(result.stdout)
    assert result.exit_code == 2 and report["failure"]["id"] == "scrcpy.mirror_ended"
    assert "Could not" in report["error"]
    assert "192.0.2.7" not in report["error"] and "\x1b" not in report["error"]


def test_start_error_is_reported(device, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("blocked")
    monkeypatch.setattr(mirror.subprocess, "Popen", refuse)
    result = run("--yes")
    assert result.exit_code == 2 and "could not start" in result.stderr


@pytest.mark.parametrize("key,value,failure", [
    ("ro.build.version.sdk", "19", "scrcpy.mirror_ended"),
    ("ro.build.version.sdk", None, "device.unanswered"),
    ("--version", "scrcpy 1.25", "scrcpy.too_old"),
    ("--version", "something else", "scrcpy.version_unverified"),
])
def test_refusals_start_nothing(device, key, value, failure):
    device[0][key] = value
    result = run("--yes", "--json")
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == failure
    assert device[1] == []


def test_model_text_cannot_shape_the_window_title(device):
    device[0]["ro.product.model"] = "Bad\t--name;\"x"
    assert run("--yes").exit_code == 0
    assert title(device[1]) == "ADAPT Mirror - Bad--namex"
