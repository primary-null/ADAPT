"""Read the screen with ADAPT's own `app_process` helper instead of `uiautomator dump`.

The helper (`resources/ui_bridge/AdaptUiBridge.java`, built by `scripts/build_ui_bridge.py`)
registers its own UiAutomation client, reads every interactive window without waiting for the
screen to go idle, prints one JSON line and always unregisters; a watchdog ends it after a hard
time limit. This module checks the packaged jar against its SHA-256 receipt, copies it to
`/data/local/tmp` once per version (only when the session may write to the device), runs it
through the caller's guarded adb runner, and maps its answer onto ADAPT's node list and
`UiDumpError` reasons.

Android UiAutomation API: https://developer.android.com/reference/android/app/UiAutomation
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from adapt_adb import helper_jar
from adapt_adb.helper_jar import HelperBundle
from adapt_adb.render.ui_summary import (
    _TEXT_DECODE,
    UiDumpError,
    _validate_display,
    arrange,
    find_automation_holder,
    is_layout,
    make_tree,
    node_state,
)

RESOURCE = Path(__file__).resolve().parents[1] / "resources" / "ui_bridge"
ENTRY = "org.adaptadb.ui.AdaptUiBridge"
NAME = "adapt-ui-bridge"
JAR_NAME = f"{NAME}.jar"
SOURCE_NAME = "AdaptUiBridge.java"
MARKER = "ADAPT_UI_JSON "
# The helper's own hard limit; the host waits a little longer so the helper, not adb, ends first.
HELPER_TIMEOUT_MS = 8000
MIN_HELPER_TIMEOUT_MS = 1500
HOST_GRACE_S = 7
# Nodes the helper may print before ADAPT filters and caps them to `max_nodes`.
HELPER_NODE_CAP = 1500

# Exit codes the helper uses (see AdaptUiBridge.java).
EXIT_BUSY, EXIT_NO_WINDOW, EXIT_TIMEOUT, EXIT_DISPLAY_UNSUPPORTED = 3, 4, 5, 7
_ERROR_REASONS = {"busy": "automation_busy", "no_window": "no_window", "timeout": "timeout",
                  "display_unsupported": "display_unsupported"}
_EXIT_REASONS = {EXIT_BUSY: "automation_busy", EXIT_NO_WINDOW: "no_window", EXIT_TIMEOUT: "timeout",
                 EXIT_DISPLAY_UNSUPPORTED: "display_unsupported"}
_MESSAGES = {
    "automation_busy": "Another UI automation client holds the phone's accessibility automation slot, "
                       "so ADAPT's screen reader could not register.",
    "no_window": "ADAPT's screen reader found no window to read: the screen is off or locked, or a transition was in progress.",
    "timeout": "ADAPT's screen reader did not finish in time; it unregistered itself and stopped.",
    "display_unsupported": "Reading a secondary display requires Android 11 or newer.",
    "failed": "ADAPT's screen reader failed.",
}
# Window types whose nodes are read. System bars and the keyboard are left out unless they are
# the active window, so a label such as "Home" or "Done" keeps matching the app, as it did with
# `uiautomator dump` (which read only the active window).
_READ_WINDOW_TYPES = {"application", "active_root"}

BACKEND_ENV = "ADAPT_UI_BACKEND"
BACKENDS = ("auto", "helper", "uiautomator")


class UiBridgeBundleError(RuntimeError):
    """The packaged helper jar does not match its build receipt (or is missing)."""

    failure_id = "app.ui_dump_failed"


def load_bundle(resource: Path = RESOURCE) -> HelperBundle:
    """Return the packaged helper after checking jar and source against `build.json`."""
    try:
        return helper_jar.load(resource, NAME, SOURCE_NAME, ENTRY)
    except helper_jar.HelperBundleError as exc:
        raise UiBridgeBundleError(f"{exc} Rebuild the UI helper with scripts/build_ui_bridge.py.") from exc


def backend_choice(environ: Any = None) -> str:
    """`ADAPT_UI_BACKEND`: `uiautomator` forces the old path, `helper` forces the helper, else `auto`."""
    import os

    value = ((environ if environ is not None else os.environ).get(BACKEND_ENV) or "").strip().lower()
    return value if value in BACKENDS else "auto"


_VERIFIED = helper_jar.VERIFIED


def ensure_helper(adb_path: Path, serial: str, runner: Any, bundle: HelperBundle) -> bool:
    """Make sure the helper jar is on the device; return True when it had to be copied."""
    try:
        return helper_jar.ensure(adb_path, serial, runner, bundle, "ADAPT's screen reader")
    except helper_jar.HelperCopyError as exc:
        raise UiDumpError("failed", str(exc), exit_code=exc.exit_code) from None


def helper_argv(adb_path: Path, serial: str, bundle: HelperBundle, *, timeout_ms: int, node_cap: int,
                display: int | None = None) -> list[str]:
    """`adb -s SERIAL shell app_process -Djava.class.path=JAR / ENTRY dump MS CAP [DISPLAY]`: one plain command,
    no environment assignment or shell syntax, so it passes the ordinary argv guard unchanged."""
    display = _validate_display(display)
    return [str(adb_path), "-s", serial, "shell", "app_process", f"-Djava.class.path={bundle.remote_path}", "/",
            ENTRY, "dump", str(int(timeout_ms)), str(int(node_cap)), *([str(display)] if display else [])]


def _payload(stdout: str) -> dict[str, Any] | None:
    for line in (stdout or "").splitlines():
        index = line.find(MARKER)
        if index == -1:
            continue
        try:
            value = json.loads(line[index + len(MARKER):])
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    return None


def run_helper(adb_path: Path, serial: str, runner: Any, bundle: HelperBundle, *,
               timeout_ms: int = HELPER_TIMEOUT_MS, node_cap: int = HELPER_NODE_CAP,
               display: int | None = None) -> dict[str, Any]:
    """Run the helper and return its JSON; raise `UiDumpError` with a classified reason."""
    try:
        proc = runner(helper_argv(adb_path, serial, bundle, timeout_ms=timeout_ms, node_cap=node_cap, display=display),
                      capture_output=True, **_TEXT_DECODE, check=False,
                      timeout=timeout_ms / 1000 + HOST_GRACE_S)
    except subprocess.TimeoutExpired:
        raise UiDumpError("timeout", _MESSAGES["timeout"]) from None
    payload = _payload(proc.stdout or "")
    if payload is not None and payload.get("ok") is True and proc.returncode == 0:
        return payload
    if payload is not None:
        reason = _ERROR_REASONS.get(str(payload.get("error")), "failed")
    else:
        text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        # Only the helper's own exit codes or the system's "already registered" text mean busy. A
        # bare kill (137) or crash is the helper failing, not a held slot: uiautomator may still
        # work, so it must not block the fallback (seen on an Android 17 beta, where a missing main
        # looper crashed the helper with exit 137 while `uiautomator dump` succeeded).
        reason = _EXIT_REASONS.get(proc.returncode) or (
            "automation_busy" if "already registered" in text.lower() else "failed")
        if "classnotfoundexception" in text.lower() or "no such file" in text.lower():
            # The jar vanished from /data/local/tmp (cleared by someone): check again next time.
            helper_jar.forget(serial, bundle)
    holder = find_automation_holder(adb_path, serial, runner) if reason == "automation_busy" else None
    message = _MESSAGES.get(reason, _MESSAGES["failed"])
    if display and reason == "no_window":
        message = "ADAPT's screen reader found no window on the requested display."
    raise UiDumpError(reason, message, exit_code=proc.returncode, holder=holder)


def _bounds(value: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(value, list) or len(value) != 4 or not all(type(v) is int for v in value):
        return None
    x1, y1, x2, y2 = value
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _numbers(value: Any) -> list[int]:
    return value if isinstance(value, list) and all(type(v) is int for v in value) else []


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def convert(payload: dict[str, Any], max_nodes: int = 80, *, tree: bool = False) -> dict[str, Any]:
    """Turn the helper's JSON into ADAPT's ui_summary shape.

    Nodes keep the fields `parse_ui_summary` gives (text, content_desc, resource_id, class,
    clickable, bounds, center and any state) plus `window`, an index into `windows`. The active window's nodes
    come first, then the other app windows (split screen, freeform) in the order Android lists
    them, so a screen with one app reads like `uiautomator dump` did.
    """
    raw_windows = payload.get("windows")
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_windows, list) or not isinstance(raw_nodes, list):
        raise UiDumpError("failed", "ADAPT's screen reader returned an unrecognised answer.")
    windows: list[dict[str, Any]] = []
    for index, win in enumerate(raw_windows):
        win = win if isinstance(win, dict) else {}
        kind = _text(win.get("type")) or "unknown"
        active = win.get("active") is True
        read = active or kind in _READ_WINDOW_TYPES
        entry: dict[str, Any] = {"index": index, **({"id": win["id"]} if type(win.get("id")) is int else {}), "type": kind, "package": _text(win.get("package"))[:200],
                                 "title": _text(win.get("title"))[:200], "active": active, "read": read}
        bounds = _bounds(win.get("bounds"))
        if bounds is not None:
            entry["bounds"] = list(bounds)
        windows.append(entry)
    order = {w["index"]: (0 if w["active"] else 1, w["index"]) for w in windows if w["read"]}
    if not any(w["active"] for w in windows):
        # Only background windows (a status bar) and no active one: the window list had not
        # filled in yet, or the screen is off. An empty "success" would hide the screen from the
        # agent, so report no_window and let `auto` fall back to uiautomator.
        raise UiDumpError("no_window", "ADAPT's screen reader found no active window to read.")

    parents, scrollable = _numbers(payload.get("parents")), _numbers(payload.get("scrollable"))
    ranked: list[tuple[tuple[int, int], int, dict[str, Any], int, bool]] = []
    for position, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict) or type(raw.get("w")) is not int or raw["w"] not in order:
            continue
        parsed = _bounds(raw.get("bounds"))
        if parsed is None:
            continue
        cls_name = _text(raw.get("cls"))
        text, content_desc = _text(raw.get("text")), _text(raw.get("desc"))
        clickable = raw.get("click") is True
        editable = raw.get("edit") is True or "EditText" in cls_name or "AutoCompleteTextView" in cls_name
        interactive = clickable or raw.get("long") is True or raw.get("check") is True or editable
        if not interactive and not (text or content_desc):
            continue
        x1, y1, x2, y2 = parsed
        node = {"text": text, "content_desc": content_desc, "resource_id": _text(raw.get("id")), "class": cls_name,
                "clickable": clickable, "bounds": [x1, y1, x2, y2], "center": [(x1 + x2) // 2, (y1 + y2) // 2],
                "window": raw["w"],
                **node_state(enabled=raw.get("enabled") is not False, checkable=raw.get("check") is True,
                             checked=raw.get("checked") is True, selected=raw.get("selected") is True,
                             long_clickable=raw.get("long") is True)}
        # An element without a number (an unreadable answer) gets one of its own: it holds nothing.
        element = raw["i"] if type(raw.get("i")) is int else -1 - position
        ranked.append((order[raw["w"]], position, node, element, is_layout(cls_name, interactive)))
    ranked.sort(key=lambda item: (item[0], item[1]))
    holding = make_tree([], parents, scrollable)
    listed = arrange([item[2:] for item in ranked], holding, max_nodes, cut_short=payload.get("truncated") is True)
    return {**({"tree": holding} if tree else {}), **listed, "source": "helper", "window_count": sum(1 for w in windows if w["read"]), "windows": windows}


def capture_with_helper(adb_path: Path, serial: str, runner: Any, *, max_nodes: int = 80,
                        bundle: HelperBundle | None = None, timeout_ms: int = HELPER_TIMEOUT_MS,
                        tree: bool = False, display: int | None = None) -> dict[str, Any]:
    """Verify, copy if needed, run and convert. Writes only the helper jar under /data/local/tmp."""
    display = _validate_display(display)
    bundle = bundle or load_bundle()
    ensure_helper(adb_path, serial, runner, bundle)
    return convert(run_helper(adb_path, serial, runner, bundle, timeout_ms=timeout_ms, display=display), max_nodes=max_nodes, tree=tree)
