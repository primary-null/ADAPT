"""MCP tool definitions and implementations for ADAPT v1."""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import time
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import adapt_adb.adb as _adb_mod
from adapt_adb import adb_proto, flow, helper_jar, keys as input_keys, log_coverage, metrics, touch, type_helper
from adapt_adb.adb import AdbProbeError
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_guide import GUIDES
from adapt_adb.failure_report import UNSAFE_SHARED_SERVER_MESSAGE, classify, tag_payload
from adapt_adb.mcp import ui_behind, ui_refs
from adapt_adb.mcp.access import LEASED_TOOLS, MAX_AGENT_CHARS, MAX_DEVICE_LENGTH
from adapt_adb.mcp.ui_select import MATCH_MODES
from adapt_adb.render.screenshot import (  # noqa: F401
    MAX_BURST,
    MAX_BURST_INTERVAL_MS,
    MAX_REGION_SIDE,
    BurstCancelled,
    RegionError,
    capture_burst,
    capture_screenshot_jpeg,
    capture_shot,
)
from adapt_adb.render.ui_summary import STATE_KEYS, UiDumpError, UiDumpUnavailableError, capture_ui_summary, without_inner_texts
from adapt_adb.safety import is_log_mark
from adapt_adb import device_groups
from adapt_adb.input_text import (  # noqa: F401  (re-exported for callers and tests)
    MAX_PACED_TYPE_CHARS,
    MAX_TYPE_CHAR_DELAY_MS,
    MAX_NAMED_CHARACTERS,
    escape_adb_input_text,
    input_text_chunks,
    plan_input_text,
    UNMAPPABLE_REASON,
    unmappable_characters,
    unmappable_message,
)

_ORIG_GET_CONNECTED_DEVICES = _adb_mod.get_connected_devices

ALLOWED_KEYS = input_keys.KEYS
ALLOWED_LOG_LEVELS = ("V", "D", "I", "W", "E", "F")
# Developer Options profiles `dev_options_apply` accepts: the CLI's registry, so both always agree.
from adapt_adb.dev_profiles import PROFILE_NAMES, PROFILES as _PROFILE_SPECS  # noqa: E402

PROFILE_OPTIONS = tuple(sorted({option for spec in _PROFILE_SPECS for option in spec.options}))

# Argument bounds advertised in TOOL_SCHEMAS and enforced by the server's validator.
MAX_COORDINATE = 20000
DEFAULT_MAX_STRING_LENGTH = 4096
# Cap for any error message or log line built from adb/device output.
MAX_OUTPUT_TEXT_CHARS = 2000
# What an acting tool can return about the screen afterwards (see `adapt_adb.mcp.observe`).
OBSERVE_MODES = ("none", "ui", "screenshot")
MAX_INSTALL_DEVICES = 8
INSTALL_TIMEOUT_SECONDS = 120
MAX_DISPLAY_ID = 2147483647
# Nodes `ui_summary` returns unless asked for more, and the most ADAPT reads from one screen.
MAX_SUMMARY_NODES = 80
MAX_FILTERED_READ = 500
# Kept below the 60 s after which common MCP clients give up on a call.
DEFAULT_RUN_STEPS_SECONDS = 45
MAX_RUN_STEPS_SECONDS = 55


def _device_prop(*, explicit: bool = False) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "string", "minLength": 1, "maxLength": MAX_DEVICE_LENGTH}
    if explicit:
        prop["description"] = (
            "Exact transport name from list_devices. Required for this tool unless the server "
            "was started with --device naming exactly one target."
        )
    return prop


# Appended to the description of every tool that acts on the phone (see MUTATING_TOOLS).
ACTS_ON_PHONE_NOTE = (
    " Acts on the phone, so `device` must be named explicitly; ADAPT never picks a device for this tool."
)

# need_device message for a tool that acts on the phone and was called without `device`.
EXPLICIT_DEVICE_MESSAGE = (
    "This tool acts on the phone and requires an explicit `device`; ADAPT does not pick one, even "
    "when only one device is connected. Pass `device` with an exact transport from `devices[].device`, "
    "or start the server with `--device SERIAL`."
)
# Guide ID for that case. It takes effect once the failure-guide owner adds the guide; until then
# failure_report falls back to the generic need_device mapping (device.multiple).
EXPLICIT_DEVICE_FAILURE_ID = "device.explicit_required"

# Preferred guide ID for a refused command; see refused_command_error() for the fallback.
REFUSED_COMMAND_FAILURE_ID = "mcp.adb_command_refused"

REFUSED_COMMAND_MESSAGE = (
    "ADAPT's safety rules refused an adb command before it ran; it was not sent to the device."
)


# Preferred guide for a display id the phone does not list; see display_error() for the fallback.
DISPLAY_UNKNOWN_FAILURE_ID = "mcp.display_unknown"


def _coordinate_prop() -> dict[str, Any]:
    return {"type": "integer", "minimum": 0, "maximum": MAX_COORDINATE}


def _press_props() -> dict[str, Any]:
    return {
        "hold_ms": {"type": "integer", "minimum": 1, "maximum": touch.MAX_HOLD_MS,
                    "description": "Press and hold for this long instead of tapping; 800 is a usual long press."},
        "count": {"type": "integer", "minimum": 1, "maximum": touch.MAX_TAPS,
                  "description": "2 is a double tap, on the default display; not with `hold_ms`."},
    }


def _screen_words_prop(description: str) -> dict[str, Any]:
    return {"type": "array", "minItems": 1, "maxItems": flow.MAX_SCREEN_WORDS,
            "items": {"type": "string", "minLength": 1, "maxLength": 200}, "description": description}


def _condition_props() -> dict[str, Any]:
    return {
        "require": _screen_words_prop("Tap only if each of these is part of some label on the screen (any case), checked in the "
                                      "same reading that finds the element. For example the name of the item you mean to delete."),
        "forbid": _screen_words_prop("Do not tap if any of these is part of a label on the screen (any case)."),
    }


def _observe_prop() -> dict[str, Any]:
    return {
        "type": "string", "enum": list(OBSERVE_MODES), "default": "none",
        "description": "Also return the screen once it settles after the action: `ui` (as ui_summary) or `screenshot`.",
    }


def _display_prop() -> dict[str, Any]:
    return {
        "type": "integer", "minimum": 0, "maximum": MAX_DISPLAY_ID,
        "description": "Logical display id from dex_displays; omit for the default display.",
    }


def _since_prop() -> dict[str, Any]:
    return {
        "type": "string", "minLength": 18, "maxLength": 18, "pattern": r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$",
        "description": "A mark returned by log_mark (device time, MM-DD HH:MM:SS.mmm): only lines logged since then are read.",
    }


def _package_prop(description: str = "Exact application ID, for example com.example.app.") -> dict[str, Any]:
    return {"type": "string", "minLength": 3, "maxLength": 255, "description": description}


def _selector_props() -> dict[str, Any]:
    return {
        "text": {"type": "string", "minLength": 1, "maxLength": 200,
                 "description": "Visible text or content description of the element (pass this or `resource_id`)."},
        "resource_id": {"type": "string", "minLength": 1, "maxLength": 200,
                        "description": "Resource id such as com.example.app:id/login (pass this or `text`)."},
        "match": {"type": "string", "enum": list(MATCH_MODES), "default": "exact",
                  "description": "How to compare: `exact`, `ignore_case` or `contains` (part of it, any case)."},
        "near": {"type": "string", "minLength": 1, "maxLength": 200,
                 "description": "Only a match in the same row or card as the element with this label, for a button every row has. Compared like `text`."},
    }


def _pinch_distance_prop() -> dict[str, Any]:
    return {"type": "integer", "minimum": touch.MIN_DISTANCE, "maximum": touch.MAX_DISTANCE}


def _key_sequence_props() -> dict[str, Any]:
    return {
        "keys": {"type": "array", "minItems": 1, "maxItems": input_keys.MAX_KEYS, "items": {
            "type": "string", "maxLength": input_keys.MAX_KEY_CHARS, "pattern": input_keys.KEY_PATTERN,
        }},
        "repeat": {"type": "integer", "minimum": 1, "maximum": input_keys.MAX_REPEAT},
    }


def _step_args_prop() -> dict[str, Any]:
    """A step's `args`: every argument the step tools take, because strict clients need closed objects.

    `flow.validate_steps` enforces these bounds and which tool takes which argument. No `default` is
    advertised: a client that fills defaults in would add arguments the step's tool does not take.
    """
    selector = _selector_props()
    flag = {"type": "boolean"}
    return {
        "type": "object", "additionalProperties": False,
        "description": "Only the arguments the step's tool takes, as in that tool's own schema.",
        "properties": {
            **{name: _coordinate_prop() for name in ("x", "y", "x1", "y1", "x2", "y2")},
            "duration_ms": {"type": "integer", "minimum": 1, "maximum": flow.MAX_SWIPE_DURATION_MS},
            "fingers": {"type": "integer", "minimum": 1, "maximum": 2},
            "start_distance": _pinch_distance_prop(),
            "end_distance": _pinch_distance_prop(),
            "key": {"type": "string", "enum": list(flow.ALLOWED_KEYS)},
            **_key_sequence_props(),
            "text": {"type": "string", "maxLength": flow.MAX_TYPE_TEXT_CHARS,
                     "description": "type: the text to send. ui_tap_text, ui_wait: the visible text to find (1 to 200 characters)."},
            "char_delay_ms": {"type": "integer", "minimum": 0, "maximum": MAX_TYPE_CHAR_DELAY_MS},
            "resource_id": selector["resource_id"],
            "match": {key: value for key, value in selector["match"].items() if key != "default"},
            "near": selector["near"],
            "index": {"type": "integer", "minimum": 0, "maximum": flow.MAX_UI_TAP_INDEX},
            **_press_props(),
            **_condition_props(),
            "scroll_to": flag, "gone": flag,
            "timeout_s": {"type": "integer", "minimum": 1, "maximum": flow.MAX_UI_WAIT_SECONDS, "description": "ui_wait only."},
            "package": _package_prop(),
            "activity": {"type": "string", "minLength": 1, "maxLength": 255},
            "wait": flag,
            "uri": {"type": "string", "minLength": 1, "maxLength": 2000},
        },
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "doctor",
        "description": "Inspect platform-tools path, version, daemon status, OS driver/udev hints, and connected devices.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "setup_status",
        "description": "Report whether platform-tools are installed, whether setup would download or update PATH, and OS hints.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "list_devices",
        "description": "List Android devices with connection type, its source and USB speeds when reported by adb.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "device_info",
        "description": "Return model, Android SDK/release, screen resolution/density, and lock state for a device. `screen.current` is the "
                       "size in the present rotation, which taps and `bounds` use.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(),
            },
        },
    },
    {
        "name": "screenshot",
        "description": "Capture a device screenshot via `exec-out screencap -p` and scale to JPEG (max_dimension <= 1280). "
                       "To read small text, pass `region`: that part of the screen comes back at full resolution. To see a fast change, "
                       "pass `count`: several pictures taken in a row, each with its measured time.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(),
                "max_dimension": {"type": "integer", "default": 1024, "minimum": 256, "maximum": 1280},
                "quality": {"type": "integer", "default": 80, "minimum": 40, "maximum": 90},
                "region": {"type": "array", "minItems": 4, "maxItems": 4, "items": _coordinate_prop(),
                           "description": "[x1, y1, x2, y2] in screen pixels, as in ui_summary `bounds`. Not scaled unless a side is longer "
                                          f"than {MAX_REGION_SIDE} pixels; `max_dimension` is then not used."},
                "count": {"type": "integer", "default": 1, "minimum": 1, "maximum": MAX_BURST,
                          "description": "Pictures to take one after another. One capture often takes 0.3 to 1 second."},
                "interval_ms": {"type": "integer", "default": 0, "minimum": 0, "maximum": MAX_BURST_INTERVAL_MS,
                                "description": "Wanted time from the start of one picture to the next; only with `count`."},
            },
        },
    },
    {
        "name": "ui_summary",
        "description": "Read the screen and return compact interactive/labeled nodes with bounds and centers (no raw XML). "
                       "`source` says which reader answered: ADAPT's own helper (does not wait for an idle screen, reads every "
                       "app window, lists them in `windows`) or `uiautomator` dump. A clickable node without its own text has a `label`: the text inside it. Each node's `ref` can be passed to ui_tap_text. "
                       "`enabled: false` is a switched-off control and `checked` the state of a switch. `truncated: true` means part of the "
                       "screen is missing: raise `max_nodes` or use `filter`. With a menu or dialog open, `behind` has the page it covers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(),
                "compact": {"type": "boolean", "default": False,
                            "description": "Only `ref`, label, short id, `center`, `clickable` and state for each node, without texts "
                                           "that a button's label already has: much smaller."},
                "max_nodes": {"type": "integer", "default": MAX_SUMMARY_NODES, "minimum": 1, "maximum": MAX_FILTERED_READ,
                              "description": "Return at most this many nodes; `total` says how many there are."},
                "filter": {"type": "string", "minLength": 1, "maxLength": 200,
                           "description": "Only nodes whose text, description, inner label or resource id contains this (any case)."},
            },
        },
    },
    {
        "name": "tap",
        "description": "Tap screen coordinates (x, y) on the target device; `hold_ms` makes it a long press and `count: 2` a double tap."
                       + ACTS_ON_PHONE_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "x": _coordinate_prop(),
                "y": _coordinate_prop(),
                **_press_props(),
                "display": _display_prop(),
                "observe": _observe_prop(),
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "swipe",
        "description": "Swipe from (x1, y1) to (x2, y2) over duration_ms on the target device. `fingers: 2` moves two fingers side by side "
                       "around that line, on the default display and for at most 5000 ms." + ACTS_ON_PHONE_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "x1": _coordinate_prop(),
                "y1": _coordinate_prop(),
                "x2": _coordinate_prop(),
                "y2": _coordinate_prop(),
                "duration_ms": {"type": "integer", "default": 300, "minimum": 1, "maximum": 10000},
                "fingers": {"type": "integer", "default": 1, "minimum": 1, "maximum": 2},
                "display": _display_prop(),
                "observe": _observe_prop(),
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "key",
        "description": "Send one hardware key with key, or a sequence with keys. Sequences can include combinations such as CTRL+C. Repeat applies to the entire sequence." + ACTS_ON_PHONE_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "key": {
                    "type": "string",
                    "enum": list(ALLOWED_KEYS),
                },
                **_key_sequence_props(),
                "display": _display_prop(),
                "observe": _observe_prop(),
            },
        },
    },
    {
        "name": "type",
        "description": (
            "Type single-line text into the focused field. Text Android's own typing cannot produce (emoji, Chinese) is pasted "
            "instead, and the phone's clipboard is put back; the result then has `pasted`. "
            "Text can include quotes, `$`, `;`, `&`, `|`, backslashes and a literal `%s`. ADAPT quotes it for the device "
            "shell, so never pre-escape it. Set `char_delay_ms` (for example 250) to send one character per call "
            "with that pause, for terminal or IME-heavy apps that drop or double characters typed in one burst."
            + ACTS_ON_PHONE_NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "text": {"type": "string", "maxLength": 2000},
                "char_delay_ms": {"type": "integer", "minimum": 0, "maximum": MAX_TYPE_CHAR_DELAY_MS, "default": 0},
                "display": _display_prop(),
                "observe": _observe_prop(),
            },
            "required": ["text"],
        },
    },
    {
        "name": "install_apk",
        "description": "Install an APK on `device`, or on each phone in `devices` one after another (`-r` by default to keep "
                       "app data). With `devices`, `results` has one entry per phone and `ok` means all succeeded." + ACTS_ON_PHONE_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "devices": {
                    "type": "array", "minItems": 1, "maxItems": MAX_INSTALL_DEVICES, "items": _device_prop(),
                    "description": "Several exact transport names, instead of `device`.",
                },
                "apk": {"type": "string", "minLength": 1, "maxLength": 1024},
                "reinstall": {"type": "boolean", "default": True},
                "grant": {"type": "boolean", "default": False},
            },
            "required": ["apk"],
        },
    },
    {
        "name": "logcat_tail",
        "description": (
            "Read recent device-wide logcat lines (finite, never streaming, default 100, max 500, result cut to about 20 KB). "
            "To read only what one step logged, call log_mark first and pass its mark as `since`; buffers are never cleared. "
            "`coverage: gap` means the phone no longer has the log back to `since`. Narrow with `tag` and `level`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(),
                "lines": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
                "tag": {"type": "string", "maxLength": 64},
                "level": {"type": "string", "enum": list(ALLOWED_LOG_LEVELS)},
                "since": _since_prop(),
            },
        },
    },
]

TOOL_SCHEMAS.extend([
    {"name": "dex_inspect", "description": "Inspect Samsung DeX state and logical displays on one explicit target; never starts DeX or mirrors.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "dex_displays", "description": "Read existing logical display IDs without creating a virtual display or launching mirrors.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "android_versions", "description": "Read the offline Android 10-17 planning matrix, with Android 18 as a beta row; not a device certification.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "android_capabilities", "description": "Inspect version-dependent capabilities for one explicit transport without changing settings.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "developer_options_inspect", "description": "Read allowlisted Developer Options settings for one explicit target; no profile changes.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "tool_catalog", "description": "Read official tool acquisition guidance and PATH observations; never installs or executes discovered tools.",
     "inputSchema": {"type": "object", "properties": {"goal": {"type": "string", "enum": ["testing", "mirroring", "aosp-build", "lineage-build", "image-inspection", "remote-worker"]}}}},
    {"name": "app_validate", "description": "Check exact current-user package installation and optional version/debuggable expectations. Does not infer R8/signing or launch the app.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop(), "package": {"type": "string", "minLength": 1, "maxLength": 255}, "expected_version_code": {"type": "integer", "minimum": 0, "maximum": 9007199254740991}, "expected_debuggable": {"type": "boolean"}}, "required": ["device", "package"]}},
    {"name": "app_logs", "description": "Read an app's own logs (UID-filtered main and crash buffers; finite, result cut to about 20 KB). For one step's logs, call log_mark first and pass its mark as `since`; buffers are never cleared. `coverage: gap` means the phone no longer has the log back to `since`. Empty logs do not prove no crash: check app_state too.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop(), "package": {"type": "string", "minLength": 1, "maxLength": 255}, "lines": {"type": "integer", "minimum": 1, "maximum": 500}, "buffer": {"type": "string", "enum": ["main", "crash", "main,crash"]}, "level": {"type": "string", "enum": list(ALLOWED_LOG_LEVELS)}, "since": _since_prop()}, "required": ["device", "package"]}},
    {"name": "debug_app_inspect", "description": "Read persisted debug-app/wait settings on an exact device; transient runtime selection and debugger attachment remain unverified.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "diagnostic_logs", "description": "Read recent fixed-tag window/DeX/print system logs. May contain multiple apps/users or sensitive details. No verbose toggles, clearing, export or wider fallback; empty output is not a test pass.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop(), "topic": {"type": "string", "enum": ["window", "dex", "print"]}, "minutes": {"type": "integer", "minimum": 1, "maximum": 10}, "lines": {"type": "integer", "minimum": 1, "maximum": 500}, "level": {"type": "string", "enum": list(ALLOWED_LOG_LEVELS)}}, "required": ["device", "topic"]}},
    {"name": "logging_guide", "description": "Offline Samsung/vendor/window/print logging guidance; distinguishes producer verbosity, logcat filters and app debugging. Changes nothing.",
     "inputSchema": {"type": "object", "properties": {"topic": {"type": "string", "enum": ["all", "samsung", "vendor", "window", "dex", "print", "wifi", "app"]}}}},
    {"name": "build_modes", "description": "Offline developer/AI guidance distinguishing debuggable, variants, R8, profiling, signing and production evidence.",
     "inputSchema": {"type": "object", "properties": {}}},
])

TOOL_SCHEMAS.extend([
    {"name": "app_launch",
     "description": "Start an installed app so you can test it: opens its launcher activity (or the `activity` you name) and waits for the launch. "
                    "Returns launch time and the resumed activity. Next: ui_summary to see the screen, app_state to check it did not crash."
                    + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), "package": _package_prop(),
         "activity": {"type": "string", "minLength": 1, "maxLength": 255,
                      "description": "Optional activity class, such as .MainActivity or com.example.app.MainActivity. Default: the launcher activity."},
         "wait": {"type": "boolean", "default": True, "description": "Wait for the launch to complete (at most 30 s). False returns at once."},
         "observe": _observe_prop(),
     }, "required": ["package"]}},
    {"name": "app_stop",
     "description": "Stop an app's processes (force-stop) to test a cold start or end a hung app. App data and the installed build are untouched. "
                    "Next: app_launch." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {"device": _device_prop(explicit=True), "package": _package_prop()}, "required": ["package"]}},
    {"name": "app_state",
     "description": "Answer 'did the app crash?' without reading logs: whether the app is running (process ids), whether it is in the foreground, "
                    "and its last recorded exit reason (CRASH, ANR, killed, user stop; Android 11+). Next: app_logs with `since` for the stack trace.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop(), "package": _package_prop()}, "required": ["device", "package"]}},
    {"name": "app_open_link",
     "description": "Open a web link or deep link on the device (android.intent.action.VIEW) to test routing into your app. Optionally restrict it to "
                    "one app with `package`. Next: ui_summary. Only ASCII URIs with a scheme; javascript:, data: and intent: are refused."
                    + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True),
         "uri": {"type": "string", "minLength": 1, "maxLength": 2000, "description": "For example https://example.com/path or myapp://item/42. Percent-encode special characters."},
         "package": _package_prop("Optional: only this app may handle the link."),
         "observe": _observe_prop(),
     }, "required": ["uri"]}},
    {"name": "log_mark",
     "description": "Take a log mark: the device's current time. Call it just before a step, then pass the mark as `since` to app_logs or logcat_tail "
                    "to read only that step's logs. Nothing is cleared or changed.",
     "inputSchema": {"type": "object", "properties": {"device": _device_prop()}, "required": ["device"]}},
    {"name": "test_run",
     "description": "Run an app's instrumented tests (am instrument) and get pass/fail counts and failures. Waits up to `timeout_s` (default 50); if the run is "
                    "not finished it returns status `running` and a `run_id`: poll test_status. One run per device; a run is stopped after 10 minutes. "
                    "Install the app and test APKs first (install_apk)." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True),
         "test_package": {**_package_prop("Application ID of the test APK, for example com.example.app.test."), "minLength": 1},
         "runner": {"type": "string", "minLength": 1, "maxLength": 255, "description": "Instrumentation runner class, for example androidx.test.runner.AndroidJUnitRunner."},
         "class": {"type": "string", "minLength": 1, "maxLength": 255, "description": "Optional fully qualified test class; narrows the run."},
         "method": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Optional test method; needs `class`."},
         "timeout_s": {"type": "integer", "default": 50, "minimum": 1, "maximum": 55, "description": "How long to wait before returning `running`."},
     }, "required": ["test_package", "runner"]}},
    {"name": "test_status",
     "description": "Check a test run started by test_run: progress while it runs, the parsed result (counts and failures) when it has finished.",
     "inputSchema": {"type": "object", "properties": {"run_id": {"type": "string", "minLength": 12, "maxLength": 12, "description": "The run_id test_run returned."}}, "required": ["run_id"]}},
    {"name": "dev_options_apply",
     "description": "Prepare the phone for a test goal with a reversible Developer Options profile: fast-ui, touches, stay-awake, desktop-testing, "
                    "layout-debug, lifecycle-stress, performance-capture, battery-doze, rtl-large-font, accessibility-display, input-visualization, "
                    "network-degraded, background-restricted or debugger-attach (help topic dev-options lists each one's steps, API range and caveats). "
                    "performance-capture, background-restricted and debugger-attach need `package`. ADAPT stores the recovery snapshot itself and reports "
                    "whether the app must restart and whether an effect check is needed. Refused while a snapshot for this device and profile is "
                    "still pending. Always call dev_options_restore before you finish." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), "profile": {"type": "string", "enum": list(PROFILE_NAMES)},
         "package": _package_prop("Application ID for the per-app steps of profiles that take one."),
         "options": {"type": "array", "maxItems": 8, "items": {"type": "string", "enum": list(PROFILE_OPTIONS)},
                     "description": "Optional steps a profile lists (for example airplane-mode for network-degraded)."},
     }, "required": ["profile"]}},
    {"name": "dev_options_restore",
     "description": "Undo what dev_options_apply changed: restores every pending snapshot for this device (newest first) and lists what was pending. "
                    "Call it before you finish; with nothing pending it changes nothing. A setting someone else changed since is left alone and reported."
                    + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), "profile": {"type": "string", "enum": list(PROFILE_NAMES), "description": "Optional: restore only this profile."},
     }}},
    {"name": "permission_grant",
     "description": "Grant a runtime permission (for example android.permission.CAMERA) to an app so a test does not stop at the permission dialog. "
                    "Runtime permissions only. Undo with permission_revoke." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), "package": _package_prop(),
         "permission": {"type": "string", "minLength": 1, "maxLength": 255, "description": "For example android.permission.CAMERA."},
     }, "required": ["package", "permission"]}},
    {"name": "permission_revoke",
     "description": "Revoke a runtime permission from an app to test the permission-denied path. Runtime permissions only. Undo with permission_grant."
                    + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), "package": _package_prop(),
         "permission": {"type": "string", "minLength": 1, "maxLength": 255, "description": "For example android.permission.CAMERA."},
     }, "required": ["package", "permission"]}},
    {"name": "ui_tap_text",
     "description": "Tap an element by exactly one of `text`, `resource_id` or `ref`: reads the screen again, then taps the centre of the one match. "
                    "Prefer this to `tap`: no stale coordinates. Taps nothing on no match (see `suggestions`), on several matches unless you pass "
                    "`index`, or when the element behind a `ref` changed. `hold_ms` makes it a long press, `count: 2` a double tap. Before a "
                    "risky tap pass `require` and `forbid`. Next: ui_summary or ui_wait." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True), **_selector_props(),
         "ref": {"type": "string", "minLength": 2, "maxLength": 10, "pattern": ui_refs.REF_PATTERN,
                 "description": "A node's `ref` from a recent ui_summary of this device; used alone."},
         "index": {"type": "integer", "minimum": 0, "maximum": 499, "description": "Which match to tap (0-based, screen order) when several match."},
         "scroll_to": {"type": "boolean", "default": False,
                       "description": "If nothing matches, scroll down and look again (at most 8 times)."},
         **_press_props(),
         **_condition_props(),
         "observe": _observe_prop(),
     }}},
    {"name": "ui_wait",
     "description": "Wait for a screen to settle instead of sleeping: polls the UI until an element with this text or resource id appears (or, with `gone`, "
                    "disappears), for at most `timeout_s`. A timeout is a result, not an error. Next: ui_summary.",
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(), **_selector_props(),
         "gone": {"type": "boolean", "default": False, "description": "Wait for the element to disappear instead."},
         "timeout_s": {"type": "integer", "default": 10, "minimum": 1, "maximum": 55},
     }, "required": ["device"]}},
    {"name": "run_steps",
     "description": "Run 1 to 20 steps you already know on one phone in a single call, for example open an app, tap, type and check. All steps are "
                    "checked first; the run stops at the first step that fails and says which steps were done. Give a step `expect` to wait for the "
                    "next screen. For a screen you have not seen, act one step at a time." + ACTS_ON_PHONE_NOTE,
     "inputSchema": {"type": "object", "properties": {
         "device": _device_prop(explicit=True),
         "steps": {"type": "array", "minItems": flow.MIN_STEPS, "maxItems": flow.MAX_STEPS, "items": {
             "type": "object", "required": ["tool"], "additionalProperties": False, "properties": {
                 "tool": {"type": "string", "enum": list(flow.ALLOWED_STEP_TOOLS)},
                 "args": _step_args_prop(),
                 "label": {"type": "string", "minLength": 1, "maxLength": 120},
                 "screenshot": {"type": "boolean", "default": False,
                                "description": f"Return a picture of the screen after this step; at most {flow.MAX_STEP_SCREENSHOTS} steps."},
                 "expect": {"type": "object", "additionalProperties": False,
                            "description": "Wait after the step until this element shows (or, with `gone`, disappears); the step fails if it does not.",
                            "properties": {
                                **_selector_props(),
                                "gone": {"type": "boolean", "default": False},
                                "timeout_s": {"type": "integer", "default": flow.DEFAULT_EXPECT_TIMEOUT_S,
                                              "minimum": flow.MIN_EXPECT_TIMEOUT_S, "maximum": flow.MAX_EXPECT_TIMEOUT_S}}},
             }}},
         "timeout_s": {"type": "integer", "default": DEFAULT_RUN_STEPS_SECONDS, "minimum": 1, "maximum": MAX_RUN_STEPS_SECONDS,
                       "description": "No new step starts after this many seconds."},
         "observe": _observe_prop(),
     }, "required": ["steps"]}},
])
# Offline guidance as a tool, for clients that do not surface MCP resources. Same text as `adapt://`.
from adapt_adb.mcp.resources import HELP_TOPICS

TOOL_SCHEMAS.append(
    {"name": "help", "description": "Read ADAPT's built-in guidance offline: primer, this session's policy, safety rules, workflows, guides, the error reference or one failure guide. Same text as the adapt:// resources. Touches no device and holds no device data.",
     "inputSchema": {"type": "object", "properties": {
         "topic": {"type": "string", "enum": list(HELP_TOPICS)},
         "id": {"type": "string", "minLength": 1, "maxLength": 64, "description": "Failure ID such as device.unauthorized; only for topic `failure`."},
     }, "required": ["topic"]}},
)

TOOL_SCHEMAS.append(
    {
        "name": "pinch",
        "description": "Move two fingers horizontally around (x, y) on the default display. Distances are in pixels."
                       + ACTS_ON_PHONE_NOTE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _device_prop(explicit=True),
                "x": _coordinate_prop(),
                "y": _coordinate_prop(),
                "start_distance": _pinch_distance_prop(),
                "end_distance": _pinch_distance_prop(),
                "duration_ms": {"type": "integer", "default": 400, "minimum": 1, "maximum": touch.MAX_DURATION_MS},
                "observe": _observe_prop(),
            },
            "required": ["x", "y", "start_distance", "end_distance"],
        },
    }
)

for _tool_schema in TOOL_SCHEMAS:
    if _tool_schema["name"] in LEASED_TOOLS:
        _tool_schema["inputSchema"]["properties"]["agent"] = {
            "type": "string", "minLength": 1, "maxLength": MAX_AGENT_CHARS, "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$",
            "description": "Your name, only when several agents share this session: the phone is then yours until 60 s after your last action.",
        }
    _tool_schema["inputSchema"]["additionalProperties"] = False
    for _prop in _tool_schema["inputSchema"]["properties"].values():
        # Every string is length-bounded in the advertised schema, so what clients see
        # is exactly what the server enforces.
        if _prop.get("type") == "string":
            _prop.setdefault("maxLength", DEFAULT_MAX_STRING_LENGTH)


from adapt_adb.safety import ForbiddenArgv, SafetyError, validate_adb_args as _safety_validate_adb_args


class ForbiddenCommandError(ForbiddenArgv):
    """Raised when an ADB invocation violates ADAPT v1 safety rules."""


def tool_dex_inspect(device: str, *, displays_only: bool = False) -> dict[str, Any]:
    from adapt_adb.dex import DexError, inspect_device, list_displays
    try:
        return list_displays(device) if displays_only else inspect_device(device)
    except DexError as exc:
        # `error` and `message` are unchanged; the remembered guide ID makes the dispatcher's
        # `failure` object specific to this DexError (for example device.unreachable).
        payload = {"error": exc.kind, "message": "DeX inspection failed; run the targeted CLI inspection for details.", "devices": []}
        return tag_payload(payload, classify(exc, area="dex"))


def tool_android_capabilities(device: str) -> dict[str, Any]:
    from adapt_adb.android_support import AndroidSupportError, inspect_capabilities
    try:
        return inspect_capabilities(device)
    except AndroidSupportError as exc:
        return tag_payload({"error": exc.kind, "message": truncate_text(exc), "devices": []},
                           classify(exc, area="android_support"))


def tool_android_versions() -> dict[str, Any]:
    from adapt_adb.android_support import version_matrix
    return version_matrix()


def tool_developer_options_inspect(device: str) -> dict[str, Any]:
    from adapt_adb.dev_options import DevOptionsError, inspect_device
    try:
        return inspect_device(device)
    except DevOptionsError as exc:
        payload = {"error": exc.kind, "message": "Developer Options inspection failed; run the targeted CLI inspection for details.", "devices": []}
        return tag_payload(payload, classify(exc, area="dev_options"))


def tool_catalog(goal: str | None = None) -> dict[str, Any]:
    from adapt_adb.tool_catalog import build_list_report
    return build_list_report(goal)


def tool_development(name: str, **arguments: Any) -> dict[str, Any]:
    from adapt_adb import development
    from adapt_adb import diagnostics, dev_options
    operations = {"app_validate": development.validate_app, "app_logs": development.capture_logs,
                  "diagnostic_logs": diagnostics.capture_diagnostics, "logging_guide": diagnostics.logging_guide,
                  "debug_app_inspect": development.inspect_debug, "build_modes": development.build_modes}
    if "device" in arguments:
        arguments["serial"] = arguments.pop("device")
    try:
        report = operations[name](**arguments)
    except SafetyError:
        raise  # the dispatcher reports the refusal without echoing the argv
    except (ValueError, dev_options.DevOptionsError) as exc:
        # `error` and `message` are unchanged; the remembered guide ID makes the dispatcher's
        # `failure` object specific (for example device.unanswered for a phone that did not answer).
        return tag_payload({"error": "development_inspection_failed", "message": truncate_text(exc), "devices": []}, classify(exc))
    if report.get("status") in {"failed", "inconclusive", "partial"}:
        report = {**report, "error": "checks_failed" if report["status"] == "failed" else "incomplete_evidence"}
        return tag_payload(report, development.report_failure_id(report))
    return report


def validate_adb_args(argv: list[str]) -> None:
    """Enforce ADAPT v1 safety rules on ADB argv before spawning subprocess."""
    if not argv:
        raise ForbiddenCommandError("Empty command is not allowed.")

    first_name = Path(argv[0]).name.lower()
    if first_name in ("sudo", "sudo.exe"):
        raise ForbiddenCommandError("Forbidden: sudo is not allowed.")

    safety_args = argv
    if argv and Path(argv[0]).name.lower() in {"adb", "adb.exe"}:
        safety_args = argv[1:]
    try:
        _safety_validate_adb_args(safety_args)
    except ForbiddenArgv as exc:
        raise ForbiddenCommandError(str(exc)) from exc

    if safety_args and safety_args[0] == "logcat" and "-d" not in safety_args:
        raise ForbiddenCommandError("Forbidden: unbounded logcat without -d is not allowed.")


def resolve_adb() -> Path | None:
    """Resolve the adb binary, checking ADAPT_ADB / ADB_PATH first, then adapt_adb.adb.resolve_adb()."""
    for env_var in ("ADAPT_ADB", "ADB_PATH"):
        val = os.environ.get(env_var)
        if val:
            cand = Path(val)
            if cand.is_file():
                return cand.resolve()
    return _adb_mod.resolve_adb()


def truncate_text(text: Any, limit: int = MAX_OUTPUT_TEXT_CHARS, *, strip: bool = True) -> str:
    """Return text capped at `limit` characters, marking any cut with an explicit suffix."""
    value = str(text or "")
    if strip:
        value = value.strip()
    if len(value) <= limit:
        return value
    return f"{value[:limit]} [truncated {len(value) - limit} chars]"


def _adb_error_message(proc: subprocess.CompletedProcess[Any], fallback: str) -> str:
    """Bounded error text from a failed adb process (stderr, else stdout, else fallback)."""
    return truncate_text(proc.stderr or proc.stdout or fallback) or fallback


def unsafe_server_error(exc: BaseException) -> dict[str, Any]:
    """Fail closed for an unverified/unsafe shared ADB server; ADAPT did not contact it.

    The payload is a plain error dict that also remembers the specific guide ID
    (endpoint, listener, owner or version) for the dispatcher's `failure` object.
    """
    payload = {"error": "unsafe_shared_server", "message": UNSAFE_SHARED_SERVER_MESSAGE, "devices": []}
    return tag_payload(payload, classify(exc))


def refused_command_error() -> dict[str, Any]:
    """Payload for an adb argv the safety guard refused (`SafetyError`, `ForbiddenArgv`, `ForbiddenCommandError`).

    The refused argv, the exception text and any device text are deliberately not echoed.
    The MCP-specific guide is used once it exists; until then the CLI guide for refused
    arguments describes the same situation.
    """
    payload = {"error": "adb_command_refused", "message": REFUSED_COMMAND_MESSAGE, "devices": []}
    guide = REFUSED_COMMAND_FAILURE_ID if REFUSED_COMMAND_FAILURE_ID in GUIDES else "input.adb_args_refused"
    return tag_payload(payload, guide)


# ---------------------------------------------------------------------------
# Cooperative cancellation (MCP `notifications/cancelled`)
# ---------------------------------------------------------------------------
# A tool runs in a worker thread, which cannot be interrupted. The MCP dispatcher sets this event
# when the client cancels the call; long tools check it between steps (`pause`), and adb commands
# started while it is set are refused (`run_adb`) or, if already running, killed.
_CANCEL_EVENT: contextvars.ContextVar[Any] = contextvars.ContextVar("adapt_cancel_event", default=None)
_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SLEEP = time.sleep
_CANCEL_POLL_SECONDS = 0.1


class CallCancelled(Exception):
    """The MCP client cancelled this tool call; the tool stopped without finishing.

    The SDK never sends a cancelled call's result, so this guide is only a fallback.
    """

    failure_id = "internal.unclassified"


def set_cancel_event(event: Any) -> contextvars.Token:
    return _CANCEL_EVENT.set(event)


def reset_cancel_event(token: contextvars.Token) -> None:
    _CANCEL_EVENT.reset(token)


def call_cancelled() -> bool:
    event = _CANCEL_EVENT.get()
    return bool(event is not None and event.is_set())


def raise_if_cancelled() -> None:
    if call_cancelled():
        raise CallCancelled()


@contextlib.contextmanager
def uncancellable() -> Any:
    """Run cleanup (stopping what a cancelled call started) even though the call was cancelled."""
    token = _CANCEL_EVENT.set(None)
    try:
        yield
    finally:
        _CANCEL_EVENT.reset(token)


def pause(seconds: float, sleeper: Any = None) -> bool:
    """Sleep `seconds` (with `sleeper`, default `time.sleep`); True when the call was cancelled.

    With the real sleep and a cancel event, the wait ends as soon as the call is cancelled.
    """
    sleeper = _REAL_SLEEP if sleeper is None else sleeper
    event = _CANCEL_EVENT.get()
    if event is None:
        sleeper(seconds)
        return False
    if sleeper is _REAL_SLEEP:
        return bool(event.wait(max(0.0, seconds)))
    sleeper(seconds)
    return event.is_set()


def _run_cancellable(argv: list[str], event: Any, *, timeout: float | None = None, input: Any = None,
                     capture_output: bool = False, check: bool = False, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """`subprocess.run` that kills the child as soon as `event` is set (then raises `CallCancelled`)."""
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    deadline = None if timeout is None else time.monotonic() + timeout
    with subprocess.Popen(argv, **kwargs) as proc:
        pending_input = input
        while True:
            wait = _CANCEL_POLL_SECONDS if deadline is None else max(0.0, min(_CANCEL_POLL_SECONDS, deadline - time.monotonic()))
            try:
                stdout, stderr = proc.communicate(pending_input, timeout=wait)
                break
            except subprocess.TimeoutExpired:
                pending_input = None
                if event.is_set():
                    proc.kill()
                    proc.communicate()
                    raise CallCancelled() from None
                if deadline is not None and time.monotonic() >= deadline:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
        retcode = proc.poll()
    if check and retcode:
        raise subprocess.CalledProcessError(retcode, argv, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, retcode, stdout, stderr)


def _spawn(argv: list[str], *, cleanup: bool = False, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Run one adb command; inside a cancellable MCP call, never start one after a cancel, and kill
    a running one when the cancel arrives. A cleanup command (removing ADAPT's own temporary file)
    always runs to completion."""
    event = _CANCEL_EVENT.get()
    if event is None or cleanup:
        return subprocess.run(argv, **kwargs)
    if event.is_set():
        raise CallCancelled()
    if subprocess.run is not _REAL_SUBPROCESS_RUN:
        return subprocess.run(argv, **kwargs)  # a test's fake: nothing to kill
    return _run_cancellable(argv, event, **kwargs)


# ---------------------------------------------------------------------------
# What one call found out
# ---------------------------------------------------------------------------

class CallNotes:
    """What the current tool call resolved, for the steps after the tool itself: `observe` and the
    call log. The dispatcher makes a new one per call, so nothing in it outlives the call."""

    def __init__(self) -> None:
        self.adb_path: Path | None = None
        self.devices: list[str] = []


_CALL_NOTES: contextvars.ContextVar[CallNotes | None] = contextvars.ContextVar("adapt_call_notes", default=None)


def set_call_notes(notes: CallNotes) -> contextvars.Token:
    return _CALL_NOTES.set(notes)


def reset_call_notes(token: contextvars.Token) -> None:
    _CALL_NOTES.reset(token)


# ---------------------------------------------------------------------------
# Device leases (see `adapt_adb.mcp.leases`)
# ---------------------------------------------------------------------------
# Set by the MCP dispatcher only for a tool that acts on the phone. Called with adb's path and the
# resolved device record after the target is resolved and before any adb command on the phone;
# a returned payload refuses the call (`device_busy`).
_LEASE_GATE: contextvars.ContextVar[Any] = contextvars.ContextVar("adapt_lease_gate", default=None)
_PHONE_KEYS: dict[str, str] = {}


def set_lease_gate(gate: Any) -> contextvars.Token:
    return _LEASE_GATE.set(gate)


def reset_lease_gate(token: contextvars.Token) -> None:
    _LEASE_GATE.reset(token)


def phone_key(adb_path: Path, record: dict[str, Any]) -> str:
    """The name one phone has on every transport: its hardware serial when ADAPT can know it.

    USB serial as listed; an mDNS name carries the serial; an `IP:PORT` transport is probed once
    per process with a read-only `getprop ro.serialno` (cached; the transport name if that fails).
    """
    name = str(record.get("device") or "")
    mdns = device_groups.mdns_hardware_serial(name)
    if mdns:
        return mdns
    if record.get("transport") != "tcp" and ":" not in name:
        return name
    if name not in _PHONE_KEYS:
        try:
            probed = _probe_hardware_serial(adb_path, name)
        except (SafetyError, UnsafeAdbServerError):
            probed = None
        _PHONE_KEYS[name] = probed if probed and re.fullmatch(r"[A-Za-z0-9._]{1,64}", probed) else name
    return _PHONE_KEYS[name]


def _lease_refusal(adb_path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    gate = _LEASE_GATE.get()
    return None if gate is None else gate(adb_path, record)


def _guard_adb_command(adb_path: Path, command_args: list[str]) -> None:
    """Apply the ADAPT argv guard and the port-5037 preflight before any adb spawn."""
    validate_adb_args(command_args)
    from adapt_adb.doctor import preflight_adb_server

    preflight_adb_server(adb_path, command_args)


def guarded_runner(adb_path: Path) -> Any:
    """Return a `subprocess.run`-compatible runner that guards every adb argv it is given.

    Used for render helpers that build their own adb argv, so they pass the same
    safety check and shared-server preflight as `run_adb`.
    """

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        argv = [str(item) for item in argv]
        if not argv or argv[0] != str(adb_path):
            raise ForbiddenCommandError("Forbidden: runner only executes the resolved adb binary.")
        _guard_adb_command(adb_path, argv[1:])
        # Removing ADAPT's own temporary file runs even after a cancel, so none is left behind.
        cleanup = argv[-3:-1] == ["rm", "-f"]
        return _spawn(argv, cleanup=cleanup, **kwargs)

    return _run


def _finishing_runner(adb_path: Path) -> Any:
    """Like `guarded_runner`, for a helper that must finish after a cancel: it releases the keys or
    puts the clipboard back itself, and the device lease lasts until it has."""

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        _guard_adb_command(adb_path, argv[1:])
        return _spawn(argv, cleanup=True, **kwargs)

    return _run


def run_adb(
    adb_path: Path,
    args: list[str],
    *,
    serial: str | None = None,
    binary: bool = False,
    timeout: int = 20,
) -> subprocess.CompletedProcess[Any]:
    """Run adb safely with optional `-s <serial>`, capturing output so stdout stays clean.

    Text output is decoded as UTF-8 (device text is UTF-8) with undecodable bytes replaced.
    """
    if serial is not None and not serial:
        raise ValueError("Device serial must not be empty when targeting a device.")
    command_args = (["-s", serial] if serial is not None else []) + list(args)
    full_argv = [str(adb_path)] + command_args
    _guard_adb_command(adb_path, command_args)
    decode: dict[str, Any] = {"text": False} if binary else {"text": True, "encoding": "utf-8", "errors": "replace"}
    return _spawn(
        full_argv,
        capture_output=True,
        check=False,
        timeout=timeout,
        **decode,
    )


def parse_devices_l(output: str) -> list[dict[str, str]]:
    """Parse TAB-delimited ``adb devices -l`` without redefining serial identity."""
    identities = _adb_mod.parse_devices_short(output)
    enriched = _adb_mod.enrich_devices_long(identities, output)
    return [
        {
            "device": item["serial"],
            "state": item["state"],
            "model": item.get("model", ""),
            "product": item.get("product", ""),
            "transport": item.get("transport", "usb"),
        }
        for item in enriched
    ]


def checked_stdout(proc: subprocess.CompletedProcess[Any], operation: str) -> str:
    """Return stdout only for a successful ADB probe."""
    if proc.returncode != 0:
        raise AdbProbeError(f"{operation} failed (exit {proc.returncode})")
    return proc.stdout or ""


def list_connected_devices(adb_path: Path, *, read_connections: bool = False) -> list[dict[str, Any]]:
    """Only list_devices opts into a stream snapshot. Target resolution uses the listings alone."""
    records = None
    long_output = ""
    if _adb_mod.get_connected_devices is not _ORIG_GET_CONNECTED_DEVICES:
        identities = [
            {
                "serial": item.get("device") or item.get("serial") or "",
                "state": item.get("state", "device"),
                "model": item.get("model", ""),
                "product": item.get("product", ""),
            }
            for item in _adb_mod.get_connected_devices(adb_path)
        ]
    else:
        short_proc = run_adb(adb_path, ["devices"], timeout=10)
        identities = _adb_mod.parse_devices_short(checked_stdout(short_proc, "device enumeration"))
        long_proc = run_adb(adb_path, ["devices", "-l"], timeout=10)
        long_output = checked_stdout(long_proc, "device metadata enumeration")
        if read_connections and identities:
            # Both run_adb calls above passed the shared-server preflight.
            records = adb_proto.read_device_records(adb_path)

    devices = _adb_mod.enrich_device_connections(identities, records)
    if long_output:
        devices = _adb_mod.enrich_devices_long(devices, long_output)
    for item in devices:
        item["device"] = item.pop("serial")
        item.setdefault("model", "")
        item.setdefault("product", "")
    return devices


_GROUP_KEYS = ("phone", "same_phone_as", "preferred")


def _probe_hardware_serial(adb_path: Path, transport: str) -> str | None:
    """Read-only `getprop ro.serialno` for one ready transport; None when it cannot be read."""
    try:
        proc = run_adb(adb_path, ["shell", "getprop", "ro.serialno"], serial=transport, timeout=5)
    except (SafetyError, UnsafeAdbServerError):
        raise
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        return None
    return proc.stdout.strip() or None


def group_devices(
    adb_path: Path, devices: list[dict[str, Any]], *, requested: str | None = None
) -> list[dict[str, Any]]:
    """Add `phone`, `same_phone_as` and `preferred` to each device (see `device_groups`).

    Only ready `IP:PORT` transports that share a model with another transport are probed. With
    `requested` (a name no transport has: a hardware serial or a stale mDNS name), every ready
    `IP:PORT` transport is probed, since any of them may be that phone.
    """
    to_probe = device_groups.needs_probe(devices)
    if requested:
        to_probe = [
            d["device"] for d in devices
            if d.get("state") == "device" and d.get("transport") == "tcp"
            and device_groups.mdns_hardware_serial(d["device"]) is None
        ]
    probed = {name: _probe_hardware_serial(adb_path, name) for name in to_probe}
    return device_groups.annotate_device_groups(devices, probed)


def _compact_device_list(devices: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "device": d["device"],
            "model": d.get("model", ""),
            "state": d.get("state", ""),
        }
        for d in devices
    ]


# The transport the current tool call resolved, so a later error can name the phone it was about.
# The MCP dispatcher resets it before every call (see `attach_resolved_device`).
_RESOLVED_DEVICE: contextvars.ContextVar[str | None] = contextvars.ContextVar("adapt_resolved_device", default=None)
_FIXED_SHAPE_ERRORS = frozenset({"adb_command_refused", "unsafe_shared_server", "access_denied"})


def reset_resolved_device() -> contextvars.Token:
    """Forget the previous call's target; returns the token for `contextvars.ContextVar.reset`."""
    return _RESOLVED_DEVICE.set(None)


def restore_resolved_device(token: contextvars.Token) -> None:
    _RESOLVED_DEVICE.reset(token)


def attach_resolved_device(payload: Any) -> Any:
    """Name the resolved phone in an error that would otherwise carry an empty `devices` list.

    Errors raised before a device was resolved (unknown_device, need_device, no_adb) are left alone:
    their `devices` list is already the candidate list, or there is no device to name. Safety
    refusals keep their fixed shape.
    """
    serial = _RESOLVED_DEVICE.get()
    if not serial or not isinstance(payload, dict) or "error" not in payload or payload.get("devices") != []:
        return payload
    if payload.get("error") in _FIXED_SHAPE_ERRORS:
        return payload
    filled = {**payload, "devices": [{"device": serial, "state": "device"}]}
    filled.setdefault("device", serial)
    return filled


def _match_device(
    adb_path: Path, devices: list[dict[str, Any]], requested: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The ready device `requested` names in this listing, or the error payload."""
    matched = next((d for d in devices if d["device"] == requested), None)
    if matched is None:
        alias = device_groups.resolve_device_name(requested, group_devices(adb_path, devices, requested=requested))
        matched = next((d for d in devices if d["device"] == alias), None) if alias else None
    if matched is None:
        return None, {
            "error": "unknown_device",
            "message": f"Device '{requested}' not found among connected transports.",
            "devices": _compact_device_list(devices),
        }
    if matched.get("state") != "device":
        return None, {
            "error": "no_device",
            "message": (
                f"Device '{requested}' is in state '{matched.get('state')}'. "
                "Check unauthorized RSA prompt, missing WinUSB/udev, or run 'adapt doctor'."
            ),
            "devices": _compact_device_list(devices),
        }
    return matched, None


def transport_name(requested: str) -> str:
    """The transport `requested` names when it is a phone's hardware serial or other name; else `requested`.

    For tools that hand the name straight to adb. Any doubt leaves it unchanged, so the tool gives its own error.
    """
    adb_path = resolve_adb()
    if adb_path is None:
        return requested
    try:
        devices = list_connected_devices(adb_path)
        if any(d["device"] == requested for d in devices):
            return requested
        return device_groups.resolve_device_name(requested, group_devices(adb_path, devices, requested=requested)) or requested
    except (AdbProbeError, SafetyError, UnsafeAdbServerError, subprocess.SubprocessError, OSError, ValueError):
        return requested


def _use_device(adb_path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """Make `record` this call's target: remember it, then take its lease. A payload refuses the call."""
    serial = record["device"]
    _RESOLVED_DEVICE.set(serial)
    notes = _CALL_NOTES.get()
    if notes is not None:
        notes.adb_path = adb_path
        if serial not in notes.devices:
            notes.devices.append(serial)
    # The model is in the listing just read, so the call log can name it without another command.
    metrics.note_device_facts(record.get("model"), None, device=serial)
    return _lease_refusal(adb_path, record)


def resolve_target_device(
    adb_path: Path,
    requested_device: str | None = None,
    *,
    require_explicit: bool = False,
) -> tuple[str | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve target device serial according to MCP-V1 targeting rules.

    With `require_explicit=True` (tools that act on the phone) a call that names no device is
    answered with `need_device` and the candidate list, even if only one device is ready.

    Returns (serial, error_dict, all_devices).
    """
    try:
        devices = list_connected_devices(adb_path)
    except UnsafeAdbServerError as exc:
        return None, unsafe_server_error(exc), []
    except (AdbProbeError, subprocess.TimeoutExpired, OSError, ValueError):
        return (
            None,
            {
                "error": "adb_probe_failed",
                "message": "ADB device enumeration failed; target state is unknown.",
                "devices": [],
            },
            [],
        )
    compact = _compact_device_list(devices)
    ready = [d for d in devices if d.get("state") == "device"]

    req = (requested_device or "").strip()
    if not req and require_explicit:
        return (
            None,
            tag_payload(
                {"error": "need_device", "message": EXPLICIT_DEVICE_MESSAGE, "devices": compact},
                EXPLICIT_DEVICE_FAILURE_ID,
            ),
            devices,
        )
    if req:
        matched, error = _match_device(adb_path, devices, req)
        if matched is None:
            return None, error, devices
        refusal = _use_device(adb_path, matched)
        if refusal is not None:
            return None, refusal, devices
        return matched["device"], None, devices

    if len(ready) == 0:
        return (
            None,
            {
                "error": "no_device",
                "message": (
                    "No connected device in 'device' state. "
                    "Check unauthorized RSA prompt, missing WinUSB/udev, or run 'adapt doctor'."
                ),
                "devices": compact,
            },
            devices,
        )

    if len(ready) > 1:
        return (
            None,
            {
                "error": "need_device",
                "message": "Pass device; more than one connected.",
                "devices": compact,
            },
            devices,
        )

    refusal = _use_device(adb_path, ready[0])
    if refusal is not None:
        return None, refusal, devices
    return ready[0]["device"], None, devices


def resolve_action_target(
    adb_path: Path,
    requested_device: str | None = None,
) -> tuple[str | None, dict[str, Any] | None, list[dict[str, str]]]:
    """Resolve the target of a tool that acts on the phone: the device must be named explicitly."""
    if (requested_device or "").strip():
        return resolve_target_device(adb_path, requested_device)
    return resolve_target_device(adb_path, None, require_explicit=True)


def resolve_action_targets(adb_path: Path, requested: list[str]) -> tuple[list[str], dict[str, Any] | None]:
    """Resolve and lease every named phone from one listing, before anything is sent to any of them.

    Returns (serials, None), or ([], error) when one is missing, not ready, named twice (under two
    transport names) or in use by another session.
    """
    try:
        devices = list_connected_devices(adb_path)
    except UnsafeAdbServerError as exc:
        return [], unsafe_server_error(exc)
    except (AdbProbeError, subprocess.TimeoutExpired, OSError, ValueError):
        return [], {
            "error": "adb_probe_failed",
            "message": "ADB device enumeration failed; target state is unknown.",
            "devices": [],
        }
    records: list[dict[str, Any]] = []
    phones: set[str] = set()
    for name in requested:
        matched, error = _match_device(adb_path, devices, name.strip())
        if matched is None:
            return [], error
        phone = phone_key(adb_path, matched)
        if phone in phones:
            return [], {
                "error": "invalid_params",
                "message": f"`devices` names one phone twice ('{name}' is already in the list under another name).",
                "invalid_arguments": ["devices"],
                "devices": _compact_device_list(devices),
            }
        phones.add(phone)
        records.append(matched)
    for record in records:
        refusal = _use_device(adb_path, record)
        if refusal is not None:
            return [], refusal
    return [record["device"] for record in records], None


def _extract_version_number(adb_path: Path) -> str | None:
    try:
        proc = run_adb(adb_path, ["version"], timeout=10)
        text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        m = re.search(r"Version\s+([0-9]+(?:\.[0-9]+)+)", text)
        if m:
            return m.group(1)
        m2 = re.search(r"version\s+([0-9]+(?:\.[0-9]+)+)", text, re.IGNORECASE)
        if m2:
            return m2.group(1)
        for line in text.splitlines():
            if line.strip():
                return line.strip()
    except (subprocess.SubprocessError, OSError):
        pass
    return _adb_mod.get_adb_version(adb_path)


def tool_doctor() -> dict[str, Any]:
    """Execute the `doctor` MCP tool."""
    import adapt_adb.cli as _cli_mod
    from adapt_adb.doctor import (
        EXIT_UNSAFE_SHARED_SERVER,
        parse_platform_tools_version,
        run_doctor_checks,
    )

    active_env = getattr(_cli_mod, "_ACTIVE_DOCTOR_ENV", None)
    report = run_doctor_checks(active_env, command_name="doctor")

    checks_by_id = {
        c["id"]: c for c in report.get("checks", []) if isinstance(c, dict) and "id" in c
    }
    srv_check = checks_by_id.get("adb_server_5037", {})
    srv_details = srv_check.get("details") or {}
    srv_exit_code = srv_check.get("exit_code", 0)

    toolchain = report.get("toolchain") or {}
    report_adb_str = toolchain.get("adb_path")
    report_adb_path = Path(report_adb_str) if report_adb_str else None

    has_env_override = bool(os.environ.get("ADAPT_ADB") or os.environ.get("ADB_PATH"))
    if has_env_override:
        adb_path = resolve_adb()
    elif report_adb_path is not None:
        adb_path = report_adb_path
    elif active_env is None:
        adb_path = resolve_adb()
    else:
        adb_path = None

    host_os = (report.get("host") or {}).get("os")
    if host_os == "windows":
        is_win = True
        os_name = "windows"
    elif host_os in ("debian", "linux"):
        is_win = False
        os_name = "linux"
    else:
        is_win = sys.platform == "win32"
        os_name = "windows" if is_win else ("linux" if sys.platform.startswith("linux") else sys.platform)

    default_dir = _adb_mod.get_default_platform_tools_dir()
    managed = False
    adb_version: str | None = None

    if adb_path is not None:
        try:
            managed = adb_path.resolve().parent == default_dir.resolve()
        except OSError:
            managed = False

        if report_adb_path is not None and adb_path == report_adb_path:
            raw_pt_ver = toolchain.get("platform_tools_version")
            if raw_pt_ver:
                m_ver = re.match(r"^(\d+(?:\.\d+)+)", str(raw_pt_ver))
                adb_version = m_ver.group(1) if m_ver else str(raw_pt_ver)
        if adb_version is None:
            adb_version = _extract_version_number(adb_path)

    unsafe_server = srv_exit_code == EXIT_UNSAFE_SHARED_SERVER
    daemon = "missing_adb"
    daemon_reason: str | None = None

    if unsafe_server:
        owner = srv_details.get("owner")
        owner_uid = srv_details.get("owner_uid")
        owner_matches = srv_details.get("owner_matches_current_user")
        tmp_5037_root = bool(srv_details.get("tmp_5037_owner_is_root"))

        # Doctor already decided whether the owner is root/SYSTEM; do not re-derive it here.
        is_root_or_system = tmp_5037_root or bool(srv_details.get("owner_is_root_or_system"))

        if srv_details.get("version_mismatch"):
            daemon = "version_mismatch"
        elif is_root_or_system:
            daemon = "root_owned"
        elif owner_matches is False and (owner is not None or owner_uid is not None):
            daemon = "foreign_owner"
        else:
            daemon = "unverified"

        daemon_reason = srv_check.get("summary") or "ADB server 5037 is in an unsafe state."
    elif adb_path is not None:
        if (
            srv_details.get("listening")
            and srv_details.get("server_version")
            and adb_version
        ):
            srv_ver = parse_platform_tools_version(
                f"Version {srv_details['server_version']}"
            ).get("version_tuple")
            cli_ver = parse_platform_tools_version(f"Version {adb_version}").get(
                "version_tuple"
            )
            if srv_ver is not None and cli_ver is not None and srv_ver != cli_ver:
                unsafe_server = True
                daemon = "version_mismatch"
                daemon_reason = (
                    srv_check.get("summary")
                    or f"Running ADB server version ({srv_details.get('server_version')}) mismatches resolved adb ({adb_version})."
                )

        if not unsafe_server:
            daemon = "ok"

    devices: list[dict[str, Any]] = []
    if not unsafe_server and srv_exit_code != EXIT_UNSAFE_SHARED_SERVER and adb_path is not None:
        devices = list_connected_devices(adb_path)

    udev_status: str | None = None
    plugdev_status: bool | None = None
    if not is_win:
        deb_check = checks_by_id.get("debian_usb_permissions", {})
        deb_details = deb_check.get("details") or {}
        if "has_udev_rules" in deb_details:
            udev_status = "present" if deb_details.get("has_udev_rules") else "missing"
            plugdev_status = bool(deb_details.get("in_plugdev_group"))

    return {
        "adb_path": str(adb_path) if adb_path else None,
        "adb_version": adb_version,
        "managed": managed,
        "daemon": daemon,
        "daemon_reason": daemon_reason,
        "os": os_name,
        "driver_hint": "Google USB / WinUSB" if is_win else "udev 51-android.rules + plugdev",
        "udev": udev_status,
        "plugdev": plugdev_status,
        "devices": _compact_device_list(devices),
    }


def tool_setup_status() -> dict[str, Any]:
    """Execute the `setup_status` MCP tool."""
    from adapt_adb.doctor import parse_platform_tools_version

    adb_path = resolve_adb()
    default_dir = _adb_mod.get_default_platform_tools_dir()
    path_env = os.environ.get("PATH", "")
    path_parts = [p.strip().lower() for p in path_env.split(os.pathsep) if p.strip()]
    adb_dir_on_path = adb_path is not None and str(adb_path.parent).lower() in path_parts
    in_path = str(default_dir).lower() in path_parts or adb_dir_on_path

    if sys.platform == "win32":
        hints = ["Google USB driver if Device Manager shows Android"]
    else:
        hints = [
            "Install /etc/udev/rules.d/51-android.rules and add user to plugdev group"
        ]

    usable = False
    distribution_package = False
    if adb_path is not None:
        norm_path = str(adb_path).replace("\\", "/").lower()
        distribution_package = norm_path in ("/usr/bin/adb", "/bin/adb") or norm_path.startswith("/usr/lib/android-sdk")
        ver_str = _extract_version_number(adb_path)
        parsed = parse_platform_tools_version(f"Version {ver_str}" if ver_str else None)
        # A distribution-packaged adb is usable when it meets the minimum (doctor warns about its
        # origin instead of failing); an unparseable or older version is never usable.
        usable = bool(parsed.get("meets_minimum"))

    return {
        "installed": usable,
        "distribution_package": distribution_package,
        "adb_path": str(adb_path) if adb_path else str(default_dir / ("adb.exe" if sys.platform == "win32" else "adb")),
        "would_download": not (usable and adb_dir_on_path),
        "would_path": not in_path,
        "os_hints": hints,
    }


def tool_list_devices() -> dict[str, Any]:
    """Execute the `list_devices` MCP tool."""
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }
    try:
        devices = list_connected_devices(adb_path, read_connections=True)
    except UnsafeAdbServerError as exc:
        return unsafe_server_error(exc)
    except (AdbProbeError, subprocess.TimeoutExpired, OSError, ValueError):
        return {
            "error": "adb_probe_failed",
            "message": "ADB device enumeration failed; device state is unknown.",
            "devices": [],
        }
    devices = [
        item if item.get("same_phone_as") else {k: v for k, v in item.items() if k not in _GROUP_KEYS}
        for item in group_devices(adb_path, devices)
    ]
    result: dict[str, Any] = {"devices": devices}
    if any(d.get("same_phone_as") for d in devices):
        result["note"] = (
            "Some phones are listed under more than one transport (`same_phone_as`). They are one phone: "
            "use the transport marked `preferred`. Every tool also accepts the other name or the phone's "
            "hardware serial (`phone`)."
        )
    return result


def _optional_version_property(adb_path: Path, serial: str, name: str, pattern: str) -> str | None:
    """Keep a missing or failed optional getprop independent of the required probes."""
    try:
        proc = run_adb(adb_path, ["shell", "getprop", f"ro.build.version.{name}"], serial=serial, timeout=5)
    except (UnsafeAdbServerError, SafetyError):
        raise
    except Exception:
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        return None
    value = proc.stdout.strip()
    return value if len(value) <= 64 and re.fullmatch(pattern, value) else None


def tool_device_info(device: str | None = None) -> dict[str, Any]:
    """Execute the `device_info` MCP tool."""
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, devices = resolve_target_device(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    matched = next((d for d in devices if d["device"] == serial), {})
    try:
        model_prop = checked_stdout(
            run_adb(adb_path, ["shell", "getprop", "ro.product.model"], serial=serial),
            "model probe",
        )
        sdk_prop = checked_stdout(
            run_adb(adb_path, ["shell", "getprop", "ro.build.version.sdk"], serial=serial),
            "SDK probe",
        )
        rel_prop = checked_stdout(
            run_adb(adb_path, ["shell", "getprop", "ro.build.version.release"], serial=serial),
            "release probe",
        )
        wm_size = checked_stdout(
            run_adb(adb_path, ["shell", "wm", "size"], serial=serial), "screen-size probe"
        )
        wm_density = checked_stdout(
            run_adb(adb_path, ["shell", "wm", "density"], serial=serial),
            "screen-density probe",
        )
        dumpsys_win = checked_stdout(
            run_adb(adb_path, ["shell", "dumpsys", "window"], serial=serial),
            "lock-state probe",
        )
    except (AdbProbeError, subprocess.TimeoutExpired, OSError):
        return {
            "error": "adb_probe_failed",
            "message": "Required device information probe failed; device state is unknown.",
            "devices": [],
        }

    model = model_prop.strip() or matched.get("model") or "Unknown"
    try:
        sdk = int(sdk_prop.strip())
    except ValueError:
        sdk = 0
    release = rel_prop.strip() or ""
    sdk_full = _optional_version_property(adb_path, serial, "sdk_full", r"[0-9]+(?:\.[0-9]+)?")
    codename = _optional_version_property(adb_path, serial, "codename", r"[A-Za-z0-9_]+")
    preview = _optional_version_property(adb_path, serial, "preview_sdk", r"[0-9]+")

    # `wm` prints "Physical ..." and, when an override is active, "Override ...". The
    # override is what input coordinates are mapped against, so it wins.
    physical_size = _labelled_wm_value(wm_size, "Physical", "size", r"(\d+)x(\d+)")
    override_size = _labelled_wm_value(wm_size, "Override", "size", r"(\d+)x(\d+)")
    size_match = override_size or physical_size or re.search(r"(\d+)x(\d+)", wm_size)
    width, height = (int(size_match.group(1)), int(size_match.group(2))) if size_match else (0, 0)

    physical_density = _labelled_wm_value(wm_density, "Physical", "density", r"(\d+)")
    override_density = _labelled_wm_value(wm_density, "Override", "density", r"(\d+)")
    dens_match = override_density or physical_density or re.search(r"(\d+)", wm_density)
    density = int(dens_match.group(1)) if dens_match else 0

    screen: dict[str, Any] = {
        "width": width,
        "height": height,
        "density": density,
        **_current_screen(dumpsys_win),
    }
    if override_size or override_density:
        screen["override_active"] = True
        screen["physical"] = {
            "width": int(physical_size.group(1)) if physical_size else 0,
            "height": int(physical_size.group(2)) if physical_size else 0,
            "density": int(physical_density.group(1)) if physical_density else 0,
        }

    lock = "unknown"
    if any(
        marker in dumpsys_win
        for marker in (
            "mDreamingLockscreen=true",
            "isStatusBarKeyguard=true",
            "mShowingLockscreen=true",
        )
    ):
        lock = "locked"
    elif any(
        marker in dumpsys_win
        for marker in (
            "mDreamingLockscreen=false",
            "isStatusBarKeyguard=false",
            "mShowingLockscreen=false",
        )
    ):
        lock = "unlocked"

    fold_state = _fold_state(adb_path, serial) if sdk >= FOLD_STATE_MIN_SDK else None
    return {
        "device": serial,
        "model": model,
        "sdk": sdk,
        "sdk_full": sdk_full,
        "build_codename": codename,
        "preview_sdk": int(preview) if preview is not None else None,
        "release": release,
        "screen": screen,
        **({"fold_state": fold_state} if fold_state else {}),
        "lock": lock,
    }


def _current_screen(dumpsys_window: str) -> dict[str, Any]:
    """The default display's size as it is turned now, and its rotation in degrees, as far as Android prints them."""
    start = re.search(r"Display: mDisplayId=0\b", dumpsys_window)
    if start is None:
        return {}
    part = dumpsys_window[start.end():]
    following = re.search(r"Display: mDisplayId=\d", part)
    part = part[:following.start()] if following else part
    size = re.search(r"\bcur=(\d+)x(\d+)", part)
    rotation = re.search(r"\bmCurrentRotation=(?:ROTATION_(0|90|180|270)|([0-3]))\b", part)
    degrees = None if rotation is None else int(rotation[1]) if rotation[1] else int(rotation[2]) * 90
    return {**({"current": {"width": int(size[1]), "height": int(size[2])}} if size else {}),
            **({"rotation": degrees} if degrees is not None else {})}


FOLD_STATE_MIN_SDK = 31


def _fold_state(adb_path: Path, serial: str) -> str | None:
    """A foldable's own name for its posture, such as OPEN or HALF_FOLDED; None on any other phone."""
    try:
        proc = run_adb(adb_path, ["shell", "cmd", "device_state", "state"], serial=serial, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"Committed state: DeviceState\{identifier=\d+, name='([A-Z0-9_]{1,40})'", proc.stdout or "")
    # Every other phone has the one state DEFAULT.
    return found[1] if proc.returncode == 0 and found and found[1] != "DEFAULT" else None


def _labelled_wm_value(output: str, label: str, noun: str, value_pattern: str) -> re.Match[str] | None:
    """Match one labelled `wm size`/`wm density` line such as `Override size: 720x1600`."""
    return re.search(rf"^\s*{label}\s+{noun}\s*:\s*{value_pattern}", output, re.IGNORECASE | re.MULTILINE)


def tool_screenshot(
    device: str | None = None,
    max_dimension: int = 1024,
    quality: int = 80,
    region: list[int] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Execute the `screenshot` MCP tool.

    Returns (base64_jpeg_or_none, metadata_or_error_dict).
    """
    adb_path = resolve_adb()
    if adb_path is None:
        return None, {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_target_device(adb_path, device)
    if err is not None or serial is None:
        return None, err or {"error": "no_device", "message": "No target device.", "devices": []}

    try:
        b64_jpeg, meta = capture_screenshot_jpeg(
            adb_path,
            serial,
            max_dimension=max_dimension,
            quality=quality,
            runner=guarded_runner(adb_path),
            **({"region": region} if region is not None else {}),
        )
        return b64_jpeg, meta
    except RegionError as exc:
        return None, {"error": "invalid_params", "message": str(exc), "invalid_arguments": ["region"], "devices": []}
    except (SafetyError, UnsafeAdbServerError):
        raise  # the dispatcher reports these with their specific codes
    except Exception:
        return None, {
            "error": "screenshot_failed",
            "message": "Screenshot capture failed.",
            "devices": [],
        }


def tool_screenshot_burst(
    count: int, interval_ms: int = 0, device: str | None = None, max_dimension: int = 1024, quality: int = 80,
    region: list[int] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Several screenshots in a row: (base64 JPEGs, metadata), or ([], error)."""
    adb_path = resolve_adb()
    if adb_path is None:
        return [], {"error": "no_adb", "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.", "devices": []}
    serial, err, _ = resolve_target_device(adb_path, device)
    if err is not None or serial is None:
        return [], err or {"error": "no_device", "message": "No target device.", "devices": []}
    try:
        images, meta = capture_burst(adb_path, serial, count, interval_ms, max_dimension, quality, guarded_runner(adb_path),
                                     region, cancelled=call_cancelled)
    except BurstCancelled as exc:
        raise CallCancelled() from exc
    except RegionError as exc:
        return [], {"error": "invalid_params", "message": str(exc), "invalid_arguments": ["region"], "devices": []}
    except (SafetyError, UnsafeAdbServerError):
        raise
    except Exception:  # noqa: BLE001 - as tool_screenshot
        return [], {"error": "screenshot_failed", "message": "Screenshot capture failed.", "devices": []}
    if not images:
        return [], {"error": "screenshot_failed", "message": "The screenshot is too large for ADAPT.", "devices": []}
    return images, meta


def ui_dump_error_payload(exc: BaseException, error: str, serial: str) -> dict[str, Any]:
    """The error payload for a failed UI dump, shared by ui_summary, ui_tap_text and ui_wait.

    Carries `reason` (why uiautomator failed), the target in `device`/`devices`, and, when a
    read-only probe found one, the instrumentation `holder` that blocks UI automation.
    """
    if isinstance(exc, UiDumpError):
        reason, message, guide = exc.reason, str(exc), exc.failure_id
    elif isinstance(exc, subprocess.TimeoutExpired):
        reason, message, guide = "timeout", "uiautomator dump did not finish in time.", "app.ui_dump_idle_timeout"
    else:
        reason, message, guide = "failed", "UI dump failed: uiautomator printed no recognisable message.", "app.ui_dump_failed"
    payload: dict[str, Any] = {
        "error": error,
        "message": message,
        "reason": reason,
        "device": serial,
        "devices": [{"device": serial, "state": "device"}],
    }
    if isinstance(exc, UiDumpError):
        if exc.exit_code is not None:
            payload["exit_code"] = exc.exit_code
        if exc.holder:
            payload["holder"] = exc.holder
        source = getattr(exc, "source", None)
        if source:
            payload["source"] = source  # which reader failed: ADAPT's helper or uiautomator
        helper_reason = getattr(exc, "helper_reason", None)
        if helper_reason:
            payload["helper_reason"] = helper_reason  # why the helper failed before the fallback
    if reason in ("idle_timeout", "timeout", "automation_busy"):
        payload["fallback"] = "screenshot"
    return tag_payload(payload, guide)


def _wanted(node: dict[str, Any], part: str) -> bool:
    return any(part in str(node.get(key, "")).casefold() for key in ("text", "content_desc", "label", "resource_id"))


def _compact_node(node: dict[str, Any]) -> dict[str, Any]:
    label = node["text"] or node["content_desc"] or node.get("label", "")
    short_id = node["resource_id"].rsplit("/", 1)[-1]
    return {"ref": node["ref"], **({"label": label} if label else {}), **({"id": short_id} if short_id else {}),
            "center": node["center"], **({"clickable": True} if node["clickable"] else {}),
            **{key: node[key] for key in STATE_KEYS if key in node}}


def tool_ui_summary(device: str | None = None, *, compact: bool = False, filter: str | None = None, max_nodes: int = MAX_SUMMARY_NODES,
                    allow_device_file: bool = True) -> dict[str, Any]:
    """Execute the `ui_summary` MCP tool.

    With `allow_device_file=False` (read-only sessions) the temporary-file fallback,
    which writes and removes a file on the device, is never used.
    """
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_target_device(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    try:
        summary = capture_ui_summary(
            adb_path,
            serial,
            max_nodes=MAX_FILTERED_READ,
            runner=guarded_runner(adb_path),
            allow_device_file=allow_device_file,
            tree=True,
        )
        summary = ui_behind.add(serial, summary)
        tree = summary.pop("tree")
        nodes = summary["nodes"]
        if compact:
            nodes = without_inner_texts(nodes, tree)
        if filter:
            nodes = [node for node in nodes if _wanted(node, filter.casefold())]
            summary = {**summary, "filter": filter, "matched": len(nodes), "searched": len(summary["nodes"])}
        summary["truncated"] = summary["truncated"] or len(nodes) > max_nodes
        nodes = ui_refs.assign(serial, nodes[:max_nodes])
        if compact:
            return {"nodes": [_compact_node(node) for node in nodes], **{k: v for k, v in summary.items() if k not in {"nodes", "windows"}}}
        return {**summary, "nodes": nodes}
    except UiDumpUnavailableError:
        return {
            "error": "ui_summary_unavailable_read_only",
            "message": (
                "The direct UI dump failed, and the file-based fallback (which writes a "
                "temporary file on the device) is disabled in read-only sessions."
            ),
            "devices": [],
        }
    except (SafetyError, UnsafeAdbServerError):
        raise  # the dispatcher reports these with their specific codes
    except Exception as exc:
        return ui_dump_error_payload(exc, "ui_summary_failed", serial)


def display_error(adb_path: Path, serial: str, display: int | None) -> dict[str, Any] | None:
    """None when input may go to `display`: the default one (None), or an id the phone lists right now.

    Display ids change when a monitor or receiver reconnects, so the list is read for every call.
    """
    if display is None:
        return None
    from adapt_adb.dex import parse_logical_displays

    proc = run_adb(adb_path, ["shell", "dumpsys", "display"], serial=serial, timeout=10)
    listing = parse_logical_displays(proc.stdout or "") if proc.returncode == 0 else {"status": "unknown", "items": []}
    known = [item["id"] for item in listing["items"]]
    if display in known:
        return None
    observed = listing["status"] == "observed"
    payload = {
        "error": "unknown_display",
        "message": (
            f"This phone has no display {display} right now, so nothing was sent. Use an id from `displays`, or omit `display`."
            if observed else
            "The phone's display list could not be read, so nothing was sent. Omit `display` to use the default display."
        ),
        "displays": known,
        "devices": [],
    }
    guide = DISPLAY_UNKNOWN_FAILURE_ID if DISPLAY_UNKNOWN_FAILURE_ID in GUIDES else "mcp.invalid_params"
    return tag_payload(payload, guide)


def input_argv(display: int | None, *command: str) -> list[str]:
    """`shell input [-d DISPLAY] COMMAND...`; without `display` Android uses the default display."""
    return ["shell", "input", *(["-d", str(int(display))] if display is not None else []), *command]


def send_swipe(
    adb_path: Path, serial: str, start: tuple[int, int], end: tuple[int, int], duration_ms: int, display: int | None = None
) -> subprocess.CompletedProcess[Any]:
    points = [str(int(v)) for v in (*start, *end)]
    return run_adb(adb_path, input_argv(display, "swipe", *points, str(int(duration_ms))), serial=serial)


def bad_press(hold_ms: int | None, count: int, display: int | None) -> dict[str, Any] | None:
    """The error for a press no tool can make, or None."""
    if hold_ms is not None and count != 1:
        return {"error": "invalid_params", "message": "Pass either `hold_ms` or `count`, not both.", "devices": []}
    if count != 1 and display not in (None, 0):
        return {"error": "invalid_params", "message": "A double tap works on the default display only.", "devices": []}
    return None


def press(adb_path: Path, serial: str, x: int, y: int, *, display: int | None = None, hold_ms: int | None = None,
          count: int = 1) -> dict[str, Any]:
    """Tap, hold or double tap one place: `ok` and what was done, or the error payload."""
    if count == 2:
        failed = _run_touch(adb_path, serial, lambda bundle: touch.double_tap_argv(bundle, x, y), "double tap")
        return failed if "error" in failed else {"ok": True, "tapped": [x, y], "taps": 2}
    if hold_ms is None:
        what, proc = "tap", run_adb(adb_path, input_argv(display, "tap", str(x), str(y)), serial=serial)
    else:
        # A cancelled call must not leave the finger down: Android lifts it when the command ends by itself.
        command = input_argv(display, "swipe", *map(str, (x, y, x, y, hold_ms)))
        what, proc = "long press", _finishing_runner(adb_path)(
            [str(adb_path), "-s", serial, *command], capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=20 + hold_ms / 1000)
    if proc.returncode != 0:
        return {"error": "adb_error", "message": _adb_error_message(proc, f"{what} failed"), "devices": []}
    return {"ok": True, "tapped": [x, y], **({"held_ms": hold_ms} if hold_ms is not None else {})}


def tool_tap(x: int, y: int, device: str | None = None, display: int | None = None, hold_ms: int | None = None,
             count: int = 1) -> dict[str, Any]:
    """Execute the `tap` MCP tool."""
    bad = bad_press(hold_ms, count, display)
    if bad is not None:
        return bad
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    refusal = display_error(adb_path, serial, display)
    if refusal is not None:
        return refusal
    return press(adb_path, serial, int(x), int(y), display=display, hold_ms=hold_ms, count=count)


def tool_swipe(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration_ms: int = 300,
    device: str | None = None,
    display: int | None = None,
    fingers: int = 1,
) -> dict[str, Any]:
    """Execute the `swipe` MCP tool."""
    if fingers == 2:
        points = touch.swipe_points(x1, y1, x2, y2)
        if display not in (None, 0) or duration_ms > touch.MAX_DURATION_MS or not _on_screen_numbers(points):
            return {"error": "invalid_params", "devices": [],
                    "message": f"A two-finger swipe works on the default display, for at most {touch.MAX_DURATION_MS} ms, and "
                               f"needs {touch.SWIPE_GAP // 2} pixels of room on both sides of its line."}
        return _two_fingers(points, duration_ms, device, "two-finger swipe")
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    refusal = display_error(adb_path, serial, display)
    if refusal is not None:
        return refusal
    proc = send_swipe(adb_path, serial, (x1, y1), (x2, y2), duration_ms, display)
    if proc.returncode != 0:
        return {
            "error": "adb_error",
            "message": _adb_error_message(proc, "swipe failed"),
            "devices": [],
        }
    return {"ok": True}


def _on_screen_numbers(points: tuple[int, ...]) -> bool:
    return all(0 <= value <= flow.MAX_COORDINATE for value in points)


def tool_pinch(
    x: int, y: int, start_distance: int, end_distance: int, duration_ms: int = 400, device: str | None = None,
) -> dict[str, Any]:
    """Move and release two fingers on the default display."""
    points = touch.pinch_points(x, y, start_distance, end_distance)
    if (not _on_screen_numbers(points)
            or not all(touch.MIN_DISTANCE <= value <= touch.MAX_DISTANCE for value in (start_distance, end_distance))
            or not 1 <= duration_ms <= touch.MAX_DURATION_MS):
        return {"error": "invalid_params", "message": "Pinch coordinates, distances or duration are out of range.", "devices": []}
    return _two_fingers(points, duration_ms, device, "pinch")


def _two_fingers(points: tuple[int, ...], duration_ms: int, device: str | None, what: str) -> dict[str, Any]:
    """Run one two-finger gesture with ADAPT's touch helper, which always lifts both fingers itself."""
    adb_path = resolve_adb()
    if adb_path is None:
        return {"error": "no_adb", "message": "ADB was not found. Run 'adapt doctor'.", "devices": []}
    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}
    return _run_touch(adb_path, serial, lambda bundle: touch.move_argv(bundle, points, duration_ms), what)


def _run_touch(adb_path: Path, serial: str, make_argv: Callable[[helper_jar.HelperBundle], list[str]], what: str) -> dict[str, Any]:
    """Run one gesture with ADAPT's touch helper on a phone that is already resolved."""
    try:
        bundle = helper_jar.load(touch.RESOURCE, "adapt-touch", "AdaptTouch.java", touch.ENTRY)
        runner = guarded_runner(adb_path)
        helper_jar.ensure(adb_path, serial, runner, bundle, "ADAPT's touch helper")
        command = make_argv(bundle)
        _guard_adb_command(adb_path, ["-s", serial, *command])
        if pause(0):
            raise CallCancelled()
        # Keep the device lease until the helper lifts every finger, even if the caller cancels.
        result = _spawn(
            [str(adb_path), "-s", serial, *command], cleanup=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
    except (helper_jar.HelperBundleError, helper_jar.HelperCopyError, OSError, subprocess.SubprocessError):
        return tag_payload({"error": "gesture_failed", "message": "ADAPT's touch helper could not finish.", "devices": []},
                           "input.gesture_failed")
    output = (result.stdout or "").splitlines()
    if any(line.startswith("ADAPT_TOUCH off_screen ") for line in output):
        return {"error": "invalid_params", "message": f"This {what} falls outside the display.", "devices": []}
    if result.returncode != 0 or not any(line.startswith("ADAPT_TOUCH ok ") for line in output):
        helper_jar.forget(serial, bundle)
        return tag_payload({"error": "gesture_failed", "message": f"Android could not complete the {what}.", "devices": []},
                           "input.gesture_failed")
    return {"ok": True}


def tool_key(
    key: str | None = None, device: str | None = None, display: int | None = None, *,
    keys: list[str] | None = None, repeat: int = 1,
) -> dict[str, Any]:
    """Send one key or a bounded sequence."""
    if (key is None) == (keys is None):
        return {"error": "invalid_params", "message": "Pass either key or keys.", "devices": []}
    key_norm = key.strip().upper() if key is not None else None
    try:
        commands = input_keys.plan(keys if keys is not None else [key_norm], repeat)
    except input_keys.KeyInputError as exc:
        return tag_payload({"error": "invalid_key", "message": str(exc), "devices": []}, exc.failure_id)

    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    refusal = display_error(adb_path, serial, display)
    if refusal is not None:
        return refusal
    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        args = input_argv(display, *command[1:]) if command[0] == "input" else ["shell", *command]
        return run_adb(adb_path, args, serial=serial)

    def combine(codes: tuple[str, ...]) -> bool:
        if pause(0):
            raise CallCancelled()
        return type_helper.press(adb_path, serial, codes, runner=guarded_runner(adb_path),
                                 spawn=_finishing_runner(adb_path), display=display or 0)

    result = input_keys.send(commands, run, lambda proc: _adb_error_message(proc, "keyevent failed"), combine)
    if "error" in result:
        return {**result, "devices": []}
    if key_norm is not None and repeat == 1:
        return {"ok": True, "key": key_norm}
    return result


_TYPE_SLEEP = time.sleep


def tool_type(text: str, device: str | None = None, char_delay_ms: int = 0, display: int | None = None) -> dict[str, Any]:
    """Execute the `type` MCP tool: one `input text` per chunk (per character when paced)."""
    try:
        chunks, escaped, delay = plan_input_text(text, char_delay_ms)
        escaped = [escape_adb_input_text(chunk) for chunk in chunks]  # module attribute: tests patch it
    except (TypeError, ValueError):
        return {
            "error": "invalid_params",
            "message": (
                "type accepts single-line text without control characters, `char_delay_ms` from 0 to "
                f"{MAX_TYPE_CHAR_DELAY_MS}, and at most {MAX_PACED_TYPE_CHARS} characters when paced."
            ),
            "invalid_arguments": ["text"],
            "devices": [],
        }
    if not escaped:
        return {"ok": True, "n": 0}
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    refusal = display_error(adb_path, serial, display)
    if refusal is not None:
        return refusal
    sent = 0
    for index, (chunk, arg) in enumerate(zip(chunks, escaped)):
        if index and delay and pause(delay / 1000, _TYPE_SLEEP):
            raise CallCancelled()  # stop between characters; the dispatcher drops the result
        proc = run_adb(adb_path, input_argv(display, "text", arg), serial=serial)
        if proc.returncode != 0:
            untypable = unmappable_characters(chunk, proc.stderr)
            pasted: dict[str, Any] | None = None
            if untypable and not delay:
                if pause(0):
                    raise CallCancelled()
                try:
                    pasted = type_helper.paste(adb_path, serial, text[sent:], runner=guarded_runner(adb_path),
                                               spawn=_finishing_runner(adb_path), display=display or 0)
                except type_helper.TypeHelperError as exc:
                    return tag_payload({"error": "invalid_params", "message": str(exc), "invalid_arguments": ["text"],
                                        "typed_chars": sent, "devices": []}, exc.failure_id)
                if pasted["status"] == "ok":
                    return {"ok": True, "n": len(text), "pasted": True, "clipboard_restored": pasted["clipboard_restored"]}
            advice = type_helper.paste_message(pasted) if pasted else None
            failed = {
                "error": "adb_error",
                "message": unmappable_message(untypable, advice) if untypable else "Input text operation failed.",
                **({"reason": UNMAPPABLE_REASON, "characters": untypable[:MAX_NAMED_CHARACTERS]} if untypable else {}),
                **({"paste": pasted["status"]} if pasted else {}),
                "typed_chars": sent,
                "device": serial,
                "devices": [{"device": serial, "state": "device"}],
            }
            if pasted and pasted["status"] == "failed":
                return tag_payload(failed, "input.paste_failed")
            return tag_payload(failed, "input.text_unmappable") if untypable else failed
        sent += len(chunk)
    result: dict[str, Any] = {"ok": True, "n": len(text)}
    if len(escaped) > 1:
        result["calls"] = len(escaped)
    if delay:
        result["char_delay_ms"] = delay
    return result


def _install(adb_path: Path, serial: str, args: list[str]) -> dict[str, Any] | None:
    """Run one `adb install`; None on success, else the error payload."""
    proc = run_adb(adb_path, args, serial=serial, timeout=INSTALL_TIMEOUT_SECONDS)
    if proc.returncode == 0:
        return None
    return {
        "error": "install_failed",
        "message": _adb_error_message(proc, "install failed"),
        "devices": [],
    }


def _install_on_each(adb_path: Path, names: list[str], args: list[str], base: dict[str, Any]) -> dict[str, Any]:
    """Install on every named phone in turn. One failure does not stop the others."""
    serials, error = resolve_action_targets(adb_path, names)
    if error is not None:
        return error
    results: list[dict[str, Any]] = []
    for serial in serials:
        try:
            failed = _install(adb_path, serial, args)
        except UnsafeAdbServerError as exc:
            failed = unsafe_server_error(exc)
        except SafetyError:
            failed = refused_command_error()
        except subprocess.TimeoutExpired:
            failed = {"error": "adb_timeout", "message": f"The install did not finish within {INSTALL_TIMEOUT_SECONDS} s."}
        except OSError:
            failed = {"error": "adb_launch_failed", "message": "Could not execute ADB."}
        results.append({"device": serial, "ok": True} if failed is None else
                       {"device": serial, "ok": False, "error": failed["error"], "message": failed["message"]})
    done = sum(1 for item in results if item["ok"])
    if done == len(results):
        return {**base, "results": results}
    return {
        **base,
        "ok": False,
        "error": "install_failed",
        "message": f"Installed on {done} of {len(results)} phones; `results` says what happened on each.",
        "results": results,
        "devices": [{"device": serial, "state": "device"} for serial in serials],
    }


def tool_install_apk(
    apk: str,
    reinstall: bool = True,
    grant: bool = False,
    device: str | None = None,
    devices: list[str] | None = None,
) -> dict[str, Any]:
    """Execute the `install_apk` MCP tool (`-r` when reinstall=True) on `device`, or on each of `devices`."""
    if device is not None and devices is not None:
        return {
            "error": "invalid_params",
            "message": "Pass exactly one of `device` or `devices`.",
            "invalid_arguments": ["device", "devices"],
            "devices": [],
        }
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    args = ["install"]
    if reinstall:
        args.append("-r")
    if grant:
        args.append("-g")
    args.append(str(apk))
    base = {"ok": True, "apk": Path(apk).name, "reinstall": bool(reinstall)}
    if devices is not None:
        return _install_on_each(adb_path, devices, args, base)

    serial, err, _ = resolve_action_target(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}
    return _install(adb_path, serial, args) or base


# One tag of a logcat filter. A leading "-" would be read by logcat as an option (`-c` clears the log,
# `-f` writes a file on the phone), and a space, ":" or "," would end the tag.
_LOG_TAG_RE = re.compile(r"[^\s:,\-][^\s:,]{0,63}")


def is_log_tag(value: str) -> bool:
    """True when logcat can only read `value` as one tag, never as an option or a second filter."""
    return value.isprintable() and _LOG_TAG_RE.fullmatch(value) is not None


def tool_logcat_tail(
    lines: int = 100,
    tag: str | None = None,
    level: str | None = None,
    device: str | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Execute the `logcat_tail` MCP tool (`adb logcat -d`, default 100, max 500).

    With `since` (a `log_mark`) the window is `logcat -d -T MARK`: everything logged after the mark,
    newest `lines` kept; nothing is cleared. The result then says whether the log still reaches back
    to the mark (`coverage`, see `adapt_adb.log_coverage`).
    """
    if since is not None and not is_log_mark(since):
        return {
            "error": "invalid_params",
            "message": "`since` must be a mark returned by log_mark (MM-DD HH:MM:SS.mmm).",
            "invalid_arguments": ["since"],
            "devices": [],
        }
    tag_clean = (tag or "").strip()
    if tag_clean and not is_log_tag(tag_clean):
        return {
            "error": "invalid_params",
            "message": "`tag` must be one log tag: no leading '-', and no spaces, ':' or ','. Use `level` for the level.",
            "invalid_arguments": ["tag"],
            "devices": [],
        }
    adb_path = resolve_adb()
    if adb_path is None:
        return {
            "error": "no_adb",
            "message": "adb binary not found. Run 'adapt setup' or 'adapt doctor'.",
            "devices": [],
        }

    serial, err, _ = resolve_target_device(adb_path, device)
    if err is not None or serial is None:
        return err or {"error": "no_device", "message": "No target device.", "devices": []}

    clamped_lines = max(1, min(int(lines), 500))
    args = ["logcat", "-d", *(["-T", since] if since is not None else ["-t", str(clamped_lines)])]

    lvl = (level or "").strip().upper()
    if lvl and lvl not in ALLOWED_LOG_LEVELS:
        return {
            "error": "invalid_level",
            "message": f"Unsupported logcat level '{level}'. Allowed: {', '.join(ALLOWED_LOG_LEVELS)}",
            "devices": [],
        }

    if tag_clean:
        args.extend(["-s", f"{tag_clean}:{lvl or 'V'}"])
    elif lvl:
        args.append(f"*:{lvl}")

    proc = run_adb(adb_path, args, serial=serial, timeout=20)
    if proc.returncode != 0:
        return {
            "error": "logcat_failed",
            "message": _adb_error_message(proc, "logcat failed"),
            "devices": [],
        }

    raw_lines = [
        truncate_text(ln.rstrip("\r"), MAX_OUTPUT_TEXT_CHARS, strip=False)
        for ln in (proc.stdout or "").splitlines()
        if ln.strip() and not ln.startswith("--------- beginning of ")
    ]
    result: dict[str, Any] = {"lines": raw_lines[-clamped_lines:]}
    if since is None:
        return result
    if len(raw_lines) > clamped_lines:
        result.update({"truncated": True, "omitted": {"lines": len(raw_lines) - clamped_lines}})

    def ask(command: list[str]) -> str | None:
        try:
            answer = run_adb(adb_path, command, serial=serial, timeout=10)
        except (subprocess.SubprocessError, OSError):
            return None
        return answer.stdout or "" if answer.returncode == 0 else None

    return {**result, **log_coverage.measure(ask, log_coverage.DEFAULT_BUFFERS, since)}
