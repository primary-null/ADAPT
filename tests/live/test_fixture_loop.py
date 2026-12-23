"""The full agent loop on one real phone, through ADAPT's MCP server.

Tests run in file order and share one MCP session; each later test needs the fixture app
installed and launched by the earlier ones.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from typing import Any

import pytest

from tests.live.conftest import (
    FIXTURE_DIR,
    FIXTURE_PACKAGE as PKG,
    LiveMcp,
    ToolResult,
    decode_image,
    record_note,
    set_device_report,
)

APK = FIXTURE_DIR / "adapt-fixture.apk"
RECEIPT = FIXTURE_DIR / "build.json"
TRICKY_TEXT = 'it\'s "ok" $HOME; a&b|c 50%s \\x'
PACED_TEXT = "paced 1-2 ok"
BUSY_OUTCOMES = ("idle_timeout", "timeout")

_state: dict[str, Any] = {}


def rid(name: str) -> str:
    return f"{PKG}:id/{name}"


def ok(result: ToolResult, what: str = "") -> dict[str, Any]:
    assert not result.is_error and "error" not in result.payload, f"{what or result.name} failed: {result.describe()}"
    return result.payload


def summary(mcp: LiveMcp) -> dict[str, Any]:
    return ok(mcp.device_call("ui_summary"), "ui_summary")


def node(payload: dict[str, Any], name: str) -> dict[str, Any] | None:
    for item in payload.get("nodes") or []:
        if item.get("resource_id") == rid(name):
            return item
    return None


def echo_text(mcp: LiveMcp) -> str:
    found = node(summary(mcp), "echo")
    return "" if found is None else found.get("text") or ""


def wait_text(mcp: LiveMcp, text: str, timeout_s: int = 10) -> dict[str, Any]:
    return ok(mcp.device_call("ui_wait", text=text, timeout_s=timeout_s), f"ui_wait for {text!r}")


def need(key: str) -> None:
    if not _state.get(key):
        pytest.skip(f"needs an earlier step that did not pass: {key}")


def clear_and_focus(mcp: LiveMcp) -> None:
    ok(mcp.device_call("ui_tap_text", resource_id=rid("clear_button")), "tap Clear")
    ok(mcp.device_call("ui_tap_text", resource_id=rid("input")), "focus input")
    deadline = time.monotonic() + 5
    while echo_text(mcp) and time.monotonic() < deadline:
        time.sleep(0.3)


def wait_echo(mcp: LiveMcp, expected: str, timeout_s: float = 10) -> str:
    deadline = time.monotonic() + timeout_s
    seen = None
    while time.monotonic() < deadline:
        seen = echo_text(mcp)
        if seen == expected:
            return seen
        time.sleep(0.5)
    return seen or ""


# ---------------------------------------------------------------------------


def test_list_devices_includes_target(mcp: LiveMcp, device: str):
    payload = ok(mcp.call("list_devices"))
    entries = [d for d in payload.get("devices") or [] if d.get("device") == device]
    assert entries, f"{device} is not in list_devices: {json.dumps(payload)[:2000]}"
    assert entries[0].get("state") == "device", f"{device} is not ready: {entries[0]}"
    info = mcp.device_call("device_info").payload
    props = info.get("properties") if isinstance(info.get("properties"), dict) else info
    set_device_report({
        "model": props.get("model") or props.get("ro.product.model"),
        "manufacturer": props.get("manufacturer") or props.get("ro.product.manufacturer"),
        "android": props.get("android_version") or props.get("release") or props.get("ro.build.version.release"),
        "sdk": props.get("sdk") or props.get("api_level") or props.get("ro.build.version.sdk"),
    })
    record_note("device_info_keys", sorted(info.keys())[:40])
    _state["listed"] = True


def _verify_receipt() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_fixture_app", FIXTURE_DIR.parents[2] / "scripts/build_fixture_app.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    source_sha256 = builder.source_sha256

    assert APK.is_file() and RECEIPT.is_file(), "fixture APK or build.json missing: run scripts/build_fixture_app.py --sdk SDK"
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    actual = hashlib.sha256(APK.read_bytes()).hexdigest()
    assert actual == receipt["apk_sha256"], f"APK sha256 {actual} does not match build.json {receipt['apk_sha256']}"
    assert source_sha256() == receipt["source_sha256"], (
        "fixture sources changed since the APK was built: rerun scripts/build_fixture_app.py"
    )


def _uninstall_fixture(device: str) -> str:
    """Remove the old fixture copy, signed with an earlier throwaway key. Only ever dev.adapt.fixture."""
    from adapt_adb.adb import resolve_adb

    adb_path = resolve_adb()
    assert adb_path is not None, "adb not found"
    proc = subprocess.run([str(adb_path), "-s", device, "uninstall", PKG],
                          capture_output=True, text=True, timeout=60)
    return (proc.stdout + proc.stderr).strip()


def test_install_fixture(mcp: LiveMcp, device: str):
    need("listed")
    _verify_receipt()
    result = mcp.device_call("install_apk", apk=str(APK))
    message = json.dumps(result.payload)
    if result.is_error and ("UPDATE_INCOMPATIBLE" in message or "signatures do not match" in message.lower()):
        record_note("install", {"first_attempt": result.payload, "uninstalled_old_copy": _uninstall_fixture(device)})
        result = mcp.device_call("install_apk", apk=str(APK))
    ok(result, "install_apk")
    _state["installed"] = True


def test_launch_fixture(mcp: LiveMcp):
    need("installed")
    ok(mcp.device_call("app_stop", package=PKG), "app_stop before launch")
    ok(mcp.device_call("app_launch", package=PKG), "app_launch")
    wait_text(mcp, "Tap me", timeout_s=15)
    _state["launched"] = True


def test_ui_summary_finds_ids(mcp: LiveMcp):
    need("launched")
    payload = summary(mcp)
    expected = ["input", "counter_button", "clear_button", "counter", "busy_toggle", "link_text",
                "row_1", "row_2", "row_3", "row_4", "row_5"]
    missing = [name for name in expected if node(payload, name) is None]
    assert not missing, f"ui_summary is missing ids {missing}: {json.dumps(payload)[:3000]}"
    assert node(payload, "counter_button").get("text") == "Tap me", json.dumps(node(payload, "counter_button"))
    assert node(payload, "row_3").get("text") == "Row 3: Charlie", json.dumps(node(payload, "row_3"))


def test_tap_text_then_wait(mcp: LiveMcp):
    need("launched")
    counter = node(summary(mcp), "counter") or {}
    before = int((counter.get("text") or "Count: 0").split(":")[1])
    ok(mcp.device_call("ui_tap_text", text="Tap me"), "ui_tap_text 'Tap me'")
    wait_text(mcp, f"Count: {before + 1}")


def test_type_tricky_text_exactly(mcp: LiveMcp):
    need("launched")
    clear_and_focus(mcp)
    typed = ok(mcp.device_call("type", text=TRICKY_TEXT), "type tricky text")
    seen = wait_echo(mcp, TRICKY_TEXT)
    assert seen == TRICKY_TEXT, f"echo shows {seen!r}, typed {TRICKY_TEXT!r}; type payload: {json.dumps(typed)}"


def test_type_paced_text(mcp: LiveMcp):
    need("launched")
    clear_and_focus(mcp)
    start = time.monotonic()
    typed = ok(mcp.device_call("type", text=PACED_TEXT, char_delay_ms=100), "paced type")
    elapsed = time.monotonic() - start
    seen = wait_echo(mcp, PACED_TEXT)
    assert seen == PACED_TEXT, f"echo shows {seen!r}, typed {PACED_TEXT!r}; type payload: {json.dumps(typed)}"
    record_note("paced_type_seconds", round(elapsed, 2))
    assert elapsed >= 0.1 * (len(PACED_TEXT) - 1) * 0.8, f"paced type took only {elapsed:.2f}s: {json.dumps(typed)}"


def test_keys_del_and_back(mcp: LiveMcp):
    need("launched")
    clear_and_focus(mcp)
    ok(mcp.device_call("type", text="abc"), "type abc")
    assert wait_echo(mcp, "abc") == "abc"
    ok(mcp.device_call("key", key="DEL"), "key DEL")
    seen = wait_echo(mcp, "ab")
    assert seen == "ab", f"after DEL echo shows {seen!r}, expected 'ab'"
    ok(mcp.device_call("key", key="BACK"), "key BACK")  # closes the keyboard
    time.sleep(1)
    state = ok(mcp.device_call("app_state", package=PKG), "app_state after BACK")
    assert state.get("foreground") is True, f"one BACK (keyboard open) should keep the fixture in front: {json.dumps(state)}"
    assert node(summary(mcp), "input") is not None


def test_deep_link(mcp: LiveMcp):
    need("launched")
    ok(mcp.device_call("app_open_link", uri="adaptfixture://open/hello", package=PKG), "app_open_link")
    wait_text(mcp, "hello")
    link = node(summary(mcp), "link_text") or {}
    assert link.get("text") == "hello", f"link_text is {link}"


def test_app_state_running(mcp: LiveMcp):
    need("launched")
    state = ok(mcp.device_call("app_state", package=PKG))
    assert state.get("running") is True and state.get("pids"), f"fixture not running: {json.dumps(state)}"
    assert state.get("foreground") is True, f"fixture not in front: {json.dumps(state)}"
    exit_info = state.get("last_exit") or {}
    assert not exit_info.get("crash") or exit_info.get("at", "") < (state.get("device_time") or ""), json.dumps(state)


def test_log_mark_then_app_logs(mcp: LiveMcp):
    need("launched")
    mark = ok(mcp.device_call("log_mark"), "log_mark")["mark"]
    time.sleep(1.1)  # marks have seconds precision on some phones
    ok(mcp.device_call("ui_tap_text", text="Tap me"), "ui_tap_text 'Tap me'")
    deadline = time.monotonic() + 10
    logs: dict[str, Any] = {}
    while time.monotonic() < deadline:
        logs = ok(mcp.device_call("app_logs", package=PKG, since=mark, lines=200), "app_logs")
        if "AdaptFixture" in json.dumps(logs) and "tap count=" in json.dumps(logs):
            break
        time.sleep(1)
    text = json.dumps(logs)
    assert "AdaptFixture" in text and "tap count=" in text, f"no AdaptFixture tap line since {mark}: {text[:3000]}"
    assert "AdaptFixture: created" not in text, f"a line from before the mark came back: {text[:3000]}"


def test_screenshot_returns_image(mcp: LiveMcp):
    need("launched")
    result = mcp.device_call("screenshot")
    assert not result.is_error and result.images, f"no image: {result.describe()}"
    data = decode_image(result.images[0])
    assert data[:2] == b"\xff\xd8" and len(data) > 1000, f"not a JPEG ({len(data)} bytes): {result.describe()}"


def _busy_dump(mcp: LiveMcp, label: str) -> None:
    """One ui_summary while busy: nodes, or an error with an idle reason, never unclassified."""
    result = mcp.call("ui_summary", {"device": mcp.device}, timeout_s=180)
    if result.is_error or "error" in result.payload:
        reason = result.payload.get("reason")
        record_note(f"busy_ui_summary_{label}", {
            "outcome": "error", "reason": reason, "error": result.payload.get("error"),
            "source": result.payload.get("source"), "failure_id": (result.payload.get("failure") or {}).get("id"),
        })
        assert result.payload.get("error") != "internal_error", f"unclassified busy failure ({label}): {result.describe()}"
        assert reason in BUSY_OUTCOMES, f"busy dump ({label}) failed without an idle reason: {result.describe()}"
    else:
        record_note(f"busy_ui_summary_{label}", {
            "outcome": "nodes", "count": len(result.payload.get("nodes") or []),
            "source": result.payload.get("source"), "helper_reason": result.payload.get("helper_reason"),
            "saw_busy_text": node(result.payload, "busy_text") is not None,
        })
        assert result.payload.get("nodes"), f"busy dump ({label}) returned no nodes: {result.describe()}"


def test_busy_screen_dump_is_classified(mcp: LiveMcp, device: str):
    """Busy mode keeps the window from going idle. The default reader and plain
    `uiautomator dump` (ADAPT_UI_BACKEND=uiautomator, in a second server) are both tried."""
    need("launched")
    toggle = node(summary(mcp), "busy_toggle")
    assert toggle is not None and toggle.get("text") == "Busy: off", f"busy toggle: {toggle}"
    x, y = toggle["center"]
    ok(mcp.device_call("ui_tap_text", resource_id=rid("busy_toggle")), "turn busy on")
    time.sleep(1.5)
    try:
        _busy_dump(mcp, "default")
        plain = LiveMcp(device, env={"ADAPT_UI_BACKEND": "uiautomator"})
        try:
            _busy_dump(plain, "uiautomator")
        finally:
            plain.close()
    finally:
        # Turn busy off by coordinates: a text tap needs a screen dump, which busy mode can block.
        mcp.device_call("tap", x=int(x), y=int(y))
        time.sleep(1)
    off = mcp.device_call("ui_wait", text="Busy: off", timeout_s=15)
    record_note("busy_off_confirmed", not off.is_error)
    assert not off.is_error, f"busy mode did not turn off: {off.describe()}"


def test_app_stop(mcp: LiveMcp):
    need("launched")
    ok(mcp.device_call("app_stop", package=PKG), "app_stop")
    deadline = time.monotonic() + 10
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = ok(mcp.device_call("app_state", package=PKG), "app_state after stop")
        if state.get("running") is False:
            break
        time.sleep(1)
    assert state.get("running") is False, f"fixture still running after app_stop: {json.dumps(state)}"
