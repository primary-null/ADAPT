"""Offline tests for ADAPT's own screen reader (render/ui_bridge.py) and its wiring into ui_summary."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapt_adb.render import ui_bridge
from adapt_adb.render.ui_summary import (
    UiDumpError,
    UiDumpUnavailableError,
    capture_ui_summary,
)
from adapt_adb.safety import validate_adb_args

ADB = Path("adb")
SERIAL = "SERIAL_A"
BUNDLE = ui_bridge.load_bundle()

UI_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="From uiautomator" resource-id="" class="android.widget.Button" package="com.example"
        content-desc="" clickable="true" bounds="[0,0][100,100]" />
</hierarchy>"""


def _proc(argv: list[str], stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _helper_out(payload: dict[str, Any]) -> str:
    return "some VM noise\n" + ui_bridge.MARKER + json.dumps(payload) + "\n"


def _win(kind: str = "application", *, active: bool = False, package: str = "com.example", bounds=(0, 0, 1080, 2400)) -> dict[str, Any]:
    return {"id": 1, "type": kind, "layer": 1, "active": active, "focused": active, "title": "", "bounds": list(bounds),
            "package": package}


def _node(text: str = "", *, w: int = 0, desc: str = "", rid: str = "", cls: str = "android.widget.TextView",
          click: bool = False, bounds=(0, 0, 100, 100), **flags: bool) -> dict[str, Any]:
    return {"text": text, "desc": desc, "id": rid, "cls": cls, "click": click, "long": flags.get("long", False),
            "check": flags.get("check", False), "edit": flags.get("edit", False), "bounds": list(bounds), "w": w}


OK_PAYLOAD = {"ok": True, "mode": "windows", "schema": 1,
              "windows": [_win(active=True)], "nodes": [_node("Hello", click=True)]}


class FakeDevice:
    """Answers the helper's adb calls; records every argv after checking it against the guard."""

    def __init__(self, *, device_sha: str | None = None, helper: tuple[str, int] | None = None,
                 push_rc: int = 0, uiautomator: str = UI_XML, ps: str = "") -> None:
        self.device_sha = device_sha
        self.helper = helper if helper is not None else (_helper_out(OK_PAYLOAD), 0)
        self.push_rc = push_rc
        self.uiautomator = uiautomator
        self.ps = ps
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in argv]
        validate_adb_args(argv[1:])  # every argv the reader builds must pass the ordinary guard
        assert kwargs.get("encoding") == "utf-8" and "timeout" in kwargs
        self.calls.append(argv)
        cmd = argv[3:]
        if cmd[:2] == ["shell", "sha256sum"]:
            if self.device_sha is None:
                return _proc(argv, stderr="sha256sum: No such file or directory", returncode=1)
            return _proc(argv, stdout=f"{self.device_sha}  {cmd[2]}\n")
        if cmd[:1] == ["push"]:
            if self.push_rc == 0:
                self.device_sha = BUNDLE.sha256
            return _proc(argv, stdout="1 file pushed", returncode=self.push_rc)
        if cmd[:2] == ["shell", "app_process"]:
            if isinstance(self.helper, BaseException):
                raise self.helper
            out, rc = self.helper
            return _proc(argv, stdout=out, returncode=rc)
        if "uiautomator" in cmd:
            return _proc(argv, stdout=self.uiautomator)
        if cmd[:2] == ["shell", "ps"]:
            return _proc(argv, stdout=self.ps)
        if cmd[:2] == ["shell", "rm"]:
            return _proc(argv)
        raise AssertionError(f"unexpected adb call: {argv}")

    def kinds(self) -> list[str]:
        out = []
        for argv in self.calls:
            cmd = argv[3:]
            if cmd[:1] == ["push"]:
                out.append("push")
            elif "app_process" in cmd:
                out.append("helper")
            elif "uiautomator" in cmd:
                out.append("uiautomator")
            else:
                out.append(cmd[1] if len(cmd) > 1 else cmd[0])
        return out


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(ui_bridge.BACKEND_ENV, raising=False)
    ui_bridge._VERIFIED.clear()
    yield
    ui_bridge._VERIFIED.clear()


# ---------------------------------------------------------------- bundle and receipt

def test_packaged_bundle_matches_its_receipt():
    receipt = json.loads((ui_bridge.RESOURCE / "build.json").read_text(encoding="utf-8"))
    assert BUNDLE.sha256 == receipt["jar_sha256"]
    assert receipt["entry"] == ui_bridge.ENTRY and receipt["min_api"] == 29
    assert BUNDLE.remote_path == f"/data/local/tmp/adapt-ui-bridge-{BUNDLE.sha256[:12]}.jar"


def _copy_bundle(tmp_path: Path) -> Path:
    target = tmp_path / "ui_bridge"
    shutil.copytree(ui_bridge.RESOURCE, target)
    return target


def test_tampered_jar_is_refused(tmp_path):
    resource = _copy_bundle(tmp_path)
    (resource / ui_bridge.JAR_NAME).write_bytes(b"not the receipted jar")
    with pytest.raises(ui_bridge.UiBridgeBundleError, match="receipt"):
        ui_bridge.load_bundle(resource)


def test_edited_source_is_refused(tmp_path):
    resource = _copy_bundle(tmp_path)
    source = resource / ui_bridge.SOURCE_NAME
    source.write_bytes(source.read_bytes() + b"\n// edited\n")
    with pytest.raises(ui_bridge.UiBridgeBundleError):
        ui_bridge.load_bundle(resource)


def test_missing_receipt_is_refused(tmp_path):
    resource = _copy_bundle(tmp_path)
    (resource / "build.json").unlink()
    with pytest.raises(ui_bridge.UiBridgeBundleError):
        ui_bridge.load_bundle(resource)


def test_invalid_bundle_falls_back_in_auto_and_fails_when_forced(monkeypatch):
    def broken(resource=None):
        raise ui_bridge.UiBridgeBundleError("receipt mismatch")

    monkeypatch.setattr(ui_bridge, "load_bundle", broken)
    device = FakeDevice()
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator" and result["helper_reason"] == "bundle_invalid"
    assert "push" not in device.kinds() and "helper" not in device.kinds()

    with pytest.raises(UiDumpError) as info:
        capture_ui_summary(ADB, SERIAL, runner=FakeDevice(), backend="helper")
    assert info.value.reason == "failed"

    device = FakeDevice()
    with pytest.raises(UiDumpError, match="build receipt"):
        capture_ui_summary(ADB, SERIAL, runner=device, display=4)
    assert device.calls == []


# ---------------------------------------------------------------- copying the jar

def test_push_skipped_when_device_copy_matches():
    device = FakeDevice(device_sha=BUNDLE.sha256)
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "helper"
    assert device.kinds() == ["sha256sum", "helper"]


def test_push_when_absent_then_verified_and_cached():
    device = FakeDevice(device_sha=None)
    capture_ui_summary(ADB, SERIAL, runner=device)
    assert device.kinds() == ["sha256sum", "push", "sha256sum", "helper"]
    push = device.calls[1]
    assert push[3:] == ["push", str(BUNDLE.jar), BUNDLE.remote_path]
    capture_ui_summary(ADB, SERIAL, runner=device)
    assert device.kinds()[4:] == ["helper"]  # checked once per process, not on every read


def test_push_when_device_copy_differs():
    device = FakeDevice(device_sha="0" * 64)
    capture_ui_summary(ADB, SERIAL, runner=device)
    assert "push" in device.kinds()


def test_push_failure_falls_back_to_uiautomator():
    device = FakeDevice(device_sha=None, push_rc=1)
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator" and result["helper_reason"] == "failed"
    assert "helper" not in device.kinds()


def test_missing_jar_at_run_time_is_rechecked_next_call():
    device = FakeDevice(device_sha=BUNDLE.sha256,
                        helper=("java.lang.ClassNotFoundException: org.adaptadb.ui.AdaptUiBridge\n", 1))
    capture_ui_summary(ADB, SERIAL, runner=device)
    assert (SERIAL, BUNDLE.remote_path) not in ui_bridge._VERIFIED


def test_helper_argv_is_one_plain_command_the_guard_accepts():
    argv = ui_bridge.helper_argv(ADB, SERIAL, BUNDLE, timeout_ms=8000, node_cap=1500)
    assert argv[3:] == ["shell", "app_process", f"-Djava.class.path={BUNDLE.remote_path}", "/",
                        "org.adaptadb.ui.AdaptUiBridge", "dump", "8000", "1500"]
    assert not any("CLASSPATH=" in a for a in argv)
    validate_adb_args(argv[1:])


@pytest.mark.parametrize(("display", "suffix"), [(None, []), (0, []), (4, ["4"]), (2147483647, ["2147483647"])])
def test_helper_appends_only_secondary_display_ids(display, suffix):
    argv = ui_bridge.helper_argv(ADB, SERIAL, BUNDLE, timeout_ms=8000, node_cap=1500, display=display)
    assert argv[8:] == ["dump", "8000", "1500", *suffix]
    validate_adb_args(argv[1:])


@pytest.mark.parametrize("display", [-1, 2147483648, True, 0.0, "0"])
def test_invalid_display_id_is_refused_before_any_device_call(display):
    device = FakeDevice()
    with pytest.raises(UiDumpError, match="Display ID must be an integer"):
        ui_bridge.capture_with_helper(ADB, SERIAL, device, display=display)
    assert device.calls == []


# ---------------------------------------------------------------- read-only sessions and the switch

def test_read_only_session_never_pushes_or_runs_the_helper():
    device = FakeDevice(device_sha=None)
    result = capture_ui_summary(ADB, SERIAL, runner=device, allow_device_file=False)
    assert result["source"] == "uiautomator"
    assert device.kinds() == ["uiautomator"]


def test_read_only_session_ignores_a_forced_helper(monkeypatch):
    monkeypatch.setenv(ui_bridge.BACKEND_ENV, "helper")
    device = FakeDevice(device_sha=None)
    capture_ui_summary(ADB, SERIAL, runner=device, allow_device_file=False)
    assert device.kinds() == ["uiautomator"]


def test_read_only_session_failure_is_still_unavailable():
    device = FakeDevice(uiautomator="")
    with pytest.raises(UiDumpUnavailableError):
        capture_ui_summary(ADB, SERIAL, runner=device, allow_device_file=False)
    assert "push" not in device.kinds()


def test_env_forces_uiautomator(monkeypatch):
    monkeypatch.setenv(ui_bridge.BACKEND_ENV, "uiautomator")
    device = FakeDevice(device_sha=BUNDLE.sha256)
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator" and "helper_reason" not in result
    assert device.kinds() == ["uiautomator"]


def test_explicit_display_zero_keeps_default_fallback():
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": "timeout"}), 5))
    result = capture_ui_summary(ADB, SERIAL, runner=device, display=0)
    assert result["source"] == "uiautomator" and result["helper_reason"] == "timeout"
    assert device.kinds() == ["sha256sum", "helper", "uiautomator"]
    assert device.calls[1][8:] == ["dump", "8000", "1500"]


@pytest.mark.parametrize("value, expected", [("helper", "helper"), (" UIAutomator ", "uiautomator"), ("", "auto"),
                                             ("bogus", "auto"), (None, "auto")])
def test_backend_choice(value, expected):
    env = {} if value is None else {ui_bridge.BACKEND_ENV: value}
    assert ui_bridge.backend_choice(env) == expected


def test_forced_helper_does_not_fall_back(monkeypatch):
    monkeypatch.setenv(ui_bridge.BACKEND_ENV, "helper")
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": "timeout"}), 5))
    with pytest.raises(UiDumpError) as info:
        capture_ui_summary(ADB, SERIAL, runner=device)
    assert info.value.reason == "timeout" and info.value.source == "helper"
    assert "uiautomator" not in device.kinds()


# ---------------------------------------------------------------- parsing and node mapping

def test_nodes_keep_the_uiautomator_shape_plus_window():
    device = FakeDevice(device_sha=BUNDLE.sha256)
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["nodes"] == [{"text": "Hello", "content_desc": "", "resource_id": "", "class": "android.widget.TextView",
                                "clickable": True, "bounds": [0, 0, 100, 100], "center": [50, 50], "window": 0}]
    assert result["window_count"] == 1
    assert result["windows"][0]["type"] == "application" and result["windows"][0]["read"] is True


def test_secondary_display_uses_its_window_bounds_for_geometry():
    payload = {"ok": True, "windows": [
        _win("system", bounds=(0, 0, 1600, 40)),
        _win(active=True, bounds=(800, 40, 1600, 760)),
        _win("input_method", bounds=(0, 600, 1600, 900)),
    ], "nodes": [_node("Desktop", w=1, click=True, bounds=(850, 60, 950, 100))]}
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out(payload), 0))
    result = capture_ui_summary(ADB, SERIAL, runner=device, display=4, geometry=True, tree=True)
    assert result["nodes"][0]["center"] == [900, 80]
    assert result["geometry"] == {"screen": [0, 0, 1600, 900], "window": [800, 40, 1600, 600], "scrollables": []}
    assert "tree" in result
    assert device.kinds() == ["sha256sum", "helper"]
    assert device.calls[-1][8:] == ["dump", "8000", "1500", "4"]


def test_multiple_windows_active_first_and_system_bars_left_out():
    payload = {"ok": True, "windows": [
        _win("system", package="com.android.systemui", bounds=(0, 0, 1080, 100)),
        _win("application", package="com.left", bounds=(0, 100, 540, 2400)),
        _win("application", active=True, package="com.right", bounds=(540, 100, 1080, 2400)),
        _win("input_method", package="com.ime"),
    ], "nodes": [
        _node("12:00", w=0),
        _node("Left pane", w=1, click=True, bounds=(0, 100, 540, 200)),
        _node("Right pane", w=2, click=True, bounds=(540, 100, 1080, 200)),
        _node("Done", w=3, click=True),
    ]}
    nodes = ui_bridge.convert(payload)["nodes"]
    assert [n["text"] for n in nodes] == ["Right pane", "Left pane"]
    assert [n["window"] for n in nodes] == [2, 1]
    result = ui_bridge.convert(payload)
    assert result["window_count"] == 2
    assert [w["read"] for w in result["windows"]] == [False, True, True, False]


def test_active_system_window_is_read():
    payload = {"ok": True, "windows": [_win("system", active=True, package="com.android.systemui")],
               "nodes": [_node("Notification", w=0, click=True)]}
    assert [n["text"] for n in ui_bridge.convert(payload)["nodes"]] == ["Notification"]


def test_filtering_matches_parse_ui_summary_rules():
    payload = {"ok": True, "windows": [_win(active=True)], "nodes": [
        _node("", cls="android.widget.FrameLayout"),                       # unlabeled, not interactive
        _node("Group", cls="android.view.ViewGroup"),                       # labeled container: may name a button
        _node("", cls="android.widget.EditText"),                           # editable by class
        _node("", cls="com.example.Field", edit=True),                      # editable by flag
        _node("", cls="android.widget.CheckBox", check=True),               # checkable
        _node("bad", click=True, bounds=(10, 10, 10, 50)),                  # zero width
        _node("bad", click=True, bounds=[1, 2, 3]),                         # malformed
        _node(" padded ", desc=" desc ", rid="com.example:id/x", click=True),
        _node("orphan", w=7, click=True),                                   # unknown window
    ]}
    nodes = ui_bridge.convert(payload)["nodes"]
    assert [n["class"] for n in nodes] == ["android.view.ViewGroup", "android.widget.EditText", "com.example.Field", "android.widget.CheckBox",
                                           "android.widget.TextView"]
    assert nodes[-1]["text"] == "padded" and nodes[-1]["content_desc"] == "desc"
    assert nodes[-1]["resource_id"] == "com.example:id/x"


def test_max_nodes_applies_after_ordering():
    payload = {"ok": True, "windows": [_win(), _win(active=True)],
               "nodes": [_node(f"a{i}", w=0, click=True) for i in range(5)] + [_node(f"b{i}", w=1, click=True) for i in range(5)]}
    nodes = ui_bridge.convert(payload, max_nodes=3)["nodes"]
    assert [n["text"] for n in nodes] == ["b0", "b1", "b2"]


def test_non_ascii_text_survives():
    payload = {"ok": True, "windows": [_win(active=True)], "nodes": [_node("Wi‑Fi 設定 ✓", click=True)]}
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out(payload), 0))
    assert capture_ui_summary(ADB, SERIAL, runner=device)["nodes"][0]["text"] == "Wi‑Fi 設定 ✓"


@pytest.mark.parametrize("bad", [{"ok": True}, {"ok": True, "windows": "x", "nodes": []}])
def test_unrecognised_answer_is_failed(bad):
    with pytest.raises(UiDumpError) as info:
        ui_bridge.convert(bad)
    assert info.value.reason == "failed"


# ---------------------------------------------------------------- failure mapping

@pytest.mark.parametrize("error, rc, reason", [
    ("busy", 3, "automation_busy"),
    ("no_window", 4, "no_window"),
    ("timeout", 5, "timeout"),
    ("connect", 6, "failed"),
    ("failed", 1, "failed"),
])
def test_helper_error_mapping(error, rc, reason):
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": error, "message": "m"}), rc))
    with pytest.raises(UiDumpError) as info:
        ui_bridge.run_helper(ADB, SERIAL, device, BUNDLE)
    assert info.value.reason == reason and info.value.exit_code == rc


@pytest.mark.parametrize("stdout, rc, reason", [
    ("", 3, "automation_busy"),
    ("", 4, "no_window"),
    ("", 5, "timeout"),
    ("", 137, "failed"),
    ("Killed", 137, "failed"),
    ("java.lang.IllegalStateException: UiAutomationService already registered!", 1, "automation_busy"),
    ("ERROR: could not get idle state.", 1, "failed"),
    ("garbage", 1, "failed"),
])
def test_exit_code_and_text_mapping_without_json(stdout, rc, reason):
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(stdout, rc))
    with pytest.raises(UiDumpError) as info:
        ui_bridge.run_helper(ADB, SERIAL, device, BUNDLE)
    assert info.value.reason == reason


def test_busy_names_the_holder_and_does_not_fall_back():
    ps = "ARGS\napp_process /system/bin com.android.commands.am.Am instrument -w com.other.test/androidx.test.runner.AndroidJUnitRunner\n"
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": "busy"}), 3), ps=ps)
    with pytest.raises(UiDumpError) as info:
        capture_ui_summary(ADB, SERIAL, runner=device)
    assert info.value.reason == "automation_busy" and info.value.source == "helper"
    assert info.value.holder == "com.other.test/androidx.test.runner.AndroidJUnitRunner"
    assert info.value.failure_id == "app.ui_dump_busy"
    assert "uiautomator" not in device.kinds()


def test_host_timeout_is_classified():
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=subprocess.TimeoutExpired(["adb"], 15))
    with pytest.raises(UiDumpError) as info:
        ui_bridge.run_helper(ADB, SERIAL, device, BUNDLE)
    assert info.value.reason == "timeout"


def test_host_waits_longer_than_the_helper():
    seen: dict[str, Any] = {}

    def runner(argv, **kwargs):
        seen["argv"], seen["timeout"] = argv, kwargs["timeout"]
        return _proc(argv, stdout=_helper_out(OK_PAYLOAD))

    ui_bridge.run_helper(ADB, SERIAL, runner, BUNDLE, timeout_ms=3000)
    assert seen["argv"][-2] == "3000" and seen["timeout"] > 3


# ---------------------------------------------------------------- fallback order

@pytest.mark.parametrize("error, rc", [("timeout", 5), ("no_window", 4), ("failed", 1), ("connect", 6)])
def test_auto_falls_back_to_uiautomator_except_when_busy(error, rc):
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": error}), rc))
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator"
    assert result["nodes"][0]["text"] == "From uiautomator"
    assert result["helper_reason"] == ui_bridge._ERROR_REASONS.get(error, "failed")
    assert device.kinds() == ["sha256sum", "helper", "uiautomator"]


@pytest.mark.parametrize(("answer", "rc", "reason", "message"), [
    ({"ok": False, "error": "display_unsupported"}, 7, "display_unsupported", "Android 11"),
    ({"ok": False, "error": "no_window"}, 4, "no_window", "requested display"),
    ({"ok": False, "error": "timeout"}, 5, "timeout", "did not finish in time"),
    ({"ok": True, "windows": "unexpected", "nodes": []}, 0, "failed", "unrecognised answer"),
])
def test_secondary_display_never_falls_back_when_its_read_fails(answer, rc, reason, message):
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out(answer), rc))
    with pytest.raises(UiDumpError, match=message) as info:
        capture_ui_summary(ADB, SERIAL, runner=device, display=4)
    assert info.value.reason == reason and info.value.source == "helper"
    assert device.kinds() == ["sha256sum", "helper"]


def test_secondary_display_never_falls_back_after_a_copy_failure():
    device = FakeDevice(push_rc=1)
    with pytest.raises(UiDumpError, match="Copying ADAPT's screen reader"):
        capture_ui_summary(ADB, SERIAL, runner=device, display=4)
    assert device.kinds() == ["sha256sum", "push"]


def test_both_failing_reports_uiautomator_reason_and_helper_reason():
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out({"ok": False, "error": "timeout"}), 5),
                        uiautomator="ERROR: could not get idle state.\n")
    with pytest.raises(UiDumpError) as info:
        capture_ui_summary(ADB, SERIAL, runner=device)
    assert info.value.reason == "idle_timeout"
    assert info.value.source == "uiautomator" and info.value.helper_reason == "timeout"


def test_helper_timeout_ms_is_clamped():
    device = FakeDevice(device_sha=BUNDLE.sha256)
    capture_ui_summary(ADB, SERIAL, runner=device, helper_timeout_ms=200)
    assert device.calls[-1][-2] == str(ui_bridge.MIN_HELPER_TIMEOUT_MS)
    capture_ui_summary(ADB, SERIAL, runner=device, helper_timeout_ms=60000)
    assert device.calls[-1][-2] == str(ui_bridge.HELPER_TIMEOUT_MS)


# ---------------------------------------------------------------- MCP payloads

def test_error_payload_carries_source_and_helper_reason():
    pytest.importorskip("mcp")
    from adapt_adb.mcp.tools import ui_dump_error_payload

    exc = UiDumpError("idle_timeout", "m")
    exc.source, exc.helper_reason = "uiautomator", "timeout"
    payload = ui_dump_error_payload(exc, "ui_summary_failed", SERIAL)
    assert payload["source"] == "uiautomator" and payload["helper_reason"] == "timeout"
    assert payload["reason"] == "idle_timeout"


def test_ui_tap_text_and_ui_wait_use_the_helper(monkeypatch):
    pytest.importorskip("mcp")
    from adapt_adb.mcp import agent_tools, tools

    device = FakeDevice(device_sha=BUNDLE.sha256)
    monkeypatch.setattr(tools, "guarded_runner", lambda adb_path: device)
    nodes = agent_tools._ui_read(ADB, SERIAL, allow_device_file=True)["nodes"]
    assert nodes[0]["text"] == "Hello" and nodes[0]["window"] == 0
    deadline = agent_tools._MONOTONIC() + 4
    agent_tools._ui_read(ADB, SERIAL, allow_device_file=True, deadline=deadline)
    assert int(device.calls[-1][-2]) <= 3000  # the helper's own limit comes from the deadline
    assert "helper" in device.kinds()


def test_receipt_hash_is_the_jar_hash():
    assert hashlib.sha256(BUNDLE.jar.read_bytes()).hexdigest() == BUNDLE.sha256


def test_a_crashed_helper_falls_back_to_uiautomator():
    """Android 17 beta: the helper died with exit 137 and no JSON while uiautomator still worked."""
    crash = ("java.lang.NullPointerException: Attempt to read from field 'android.os.MessageQueue "
             "android.os.Looper.mQueue' on a null object reference\n")
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(crash, 137))
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator" and result["helper_reason"] == "failed"
    assert device.kinds() == ["sha256sum", "helper", "uiautomator"]


def test_no_active_window_is_no_window_and_falls_back():
    """Seen live: right after connecting, only the status bar was listed (not active) -> 0 nodes."""
    status_bar_only = {"ok": True, "windows": [{"type": "system", "package": "com.android.systemui", "active": False}],
                       "nodes": []}
    with pytest.raises(UiDumpError) as info:
        ui_bridge.convert(status_bar_only)
    assert info.value.reason == "no_window"
    device = FakeDevice(device_sha=BUNDLE.sha256, helper=(_helper_out(status_bar_only), 0))
    result = capture_ui_summary(ADB, SERIAL, runner=device)
    assert result["source"] == "uiautomator" and result["helper_reason"] == "no_window"
