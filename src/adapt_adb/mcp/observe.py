"""`observe`: return the screen together with the result of the action that changed it.

Runs after an acting tool succeeded (or `run_steps` stopped part-way), inside the same call: same
phone, same lease, same cancel event. The action has already happened, so nothing here can turn its result into an error; a
screen that cannot be read is reported as `observe_error` beside the action's own fields.

Any tool result can be extended with `add_screen`, so a tool that runs several actions in one call
can use it once at the end.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from adapt_adb.failure_report import tag_payload
from adapt_adb.mcp import agent_tools, ui_behind, ui_refs, ui_select
from adapt_adb.mcp import tools as _t
from adapt_adb.render import screenshot

# Waiting for two equal reads of the screen stops after about this long.
SETTLE_SECONDS = 2.5
# For `ui` the first read is the answer itself, so it may take longer than that on a slow phone.
FIRST_READ_SECONDS = 8.0
# An app needs a moment to react before the first read, and to draw between two reads.
START_DELAY_SECONDS = 0.2
READ_GAP_SECONDS = 0.15
SCREENSHOT_MAX_DIMENSION = 1024
SCREENSHOT_QUALITY = 80

_MONOTONIC = time.monotonic
_SLEEP = time.sleep

# Advice in an action's `note` that the observation has just made pointless.
_NOTES_WHEN_OBSERVED = {
    "app_launch": "A successful start is not proof the app works. Call app_state to check for a crash.",
    "app_open_link": "The system accepted the intent. A browser or chooser may need a further tap.",
    "ui_tap_text": None,
}


def _pause(seconds: float) -> None:
    if _t.pause(seconds, _SLEEP):
        raise _t.CallCancelled()


def settle(
    adb_path: Path, serial: str, *, allow_device_file: bool, first_read_s: float = FIRST_READ_SECONDS
) -> tuple[dict[str, Any], bool]:
    """Read the UI until two reads in a row are equal: (the last read or its error payload, settled).

    Compare up to 500 nodes before limiting the returned list to 80.
    """
    stop = _MONOTONIC() + SETTLE_SECONDS
    last: dict[str, Any] | None = None
    _pause(START_DELAY_SECONDS)
    while True:
        began = _MONOTONIC()
        read = agent_tools._ui_read(
            adb_path, serial, allow_device_file=allow_device_file,
            deadline=began + first_read_s if last is None else stop,
            # The reader that just worked: a failing helper is not tried again for every read.
            backend=last.get("source") if last else None,
        )
        failed = "error" in read
        if failed and (last is not None or read.get("reason") != "no_window"):
            return last or read, False
        if last is not None and ui_select.signature(read["nodes"]) == ui_select.signature(last["nodes"]):
            return read, True
        if not failed:
            last = read
        # Start another read only if one as long as this would end near the limit.
        now = _MONOTONIC()
        if now + READ_GAP_SECONDS + (now - began) > stop + 0.5:
            return last or read, False
        _pause(READ_GAP_SECONDS)


def settle_picture(adb_path: Path, serial: str) -> tuple[screenshot.Shot, bool]:
    """Take screenshots until two in a row look the same: (the last one, settled).

    Covers what the UI tree does not show, such as a web page that is still being drawn.
    """
    stop = _MONOTONIC() + SETTLE_SECONDS
    last: screenshot.Shot | None = None
    _pause(START_DELAY_SECONDS)
    while True:
        began = _MONOTONIC()
        shot = _t.capture_shot(adb_path, serial, max_dimension=SCREENSHOT_MAX_DIMENSION, quality=SCREENSHOT_QUALITY,
                               runner=_t.guarded_runner(adb_path))
        if last is not None and screenshot.same_picture(last, shot):
            return shot, True
        now = _MONOTONIC()
        took = now - began
        # A second picture is always tried, unless one alone takes longer than the whole limit.
        if took > SETTLE_SECONDS or (last is not None and now + READ_GAP_SECONDS + took > stop + 0.5):
            return shot, False
        last = shot
        _pause(READ_GAP_SECONDS)


def step_picture(adb_path: Path, serial: str) -> tuple[str | None, dict[str, Any]]:
    """(JPEG, metadata) of the screen after one step once it stands still; (None, {"error"}) when it fails."""
    try:
        shot, settled = settle_picture(adb_path, serial)
    except (_t.CallCancelled, _t.SafetyError, _t.UnsafeAdbServerError):
        raise
    except Exception:  # noqa: BLE001 - the step itself was done
        return None, {"error": "screenshot_failed"}
    return shot.b64, {**shot.meta, "settled": settled}


def _error(error: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": error, "message": f"Only reading the screen afterwards failed; the rest of this result stands. {message}", **extra}


def _look(adb_path: Path, serial: str, mode: str, *, allow_device_file: bool) -> tuple[dict[str, Any], str | None]:
    if mode == "ui":
        read, settled = settle(adb_path, serial, allow_device_file=allow_device_file)
        if "error" in read:
            extra = {key: read[key] for key in ("reason", "source", "helper_reason", "holder") if key in read}
            return {"settled": False, "observe_error": _error(read["error"], read["message"], **extra)}, None
        by = "ui"
        if settled and not any(node["text"] or node["content_desc"] for node in read["nodes"]):
            # A screen without labels (a game, a page still loading) says nothing about being ready.
            try:
                settled, by = settle_picture(adb_path, serial)[1], "picture"
            except (_t.CallCancelled, _t.SafetyError, _t.UnsafeAdbServerError):
                raise
            except Exception:  # noqa: BLE001 - the UI reading itself is good
                settled = False
        read = ui_behind.add(serial, read)
        nodes = read["nodes"][:_t.MAX_SUMMARY_NODES]
        shown = {**read, "nodes": ui_refs.assign(serial, nodes), "truncated": read["truncated"] or len(read["nodes"]) > len(nodes)}
        return {"settled": settled, "settled_by": by, "ui": shown}, None
    try:
        shot, settled = settle_picture(adb_path, serial)
    except (_t.CallCancelled, _t.SafetyError, _t.UnsafeAdbServerError):
        raise
    except Exception:  # noqa: BLE001 - any capture failure is the same news: no image, action done
        return {"settled": False, "observe_error": _error("screenshot_failed", "Screenshot capture failed.")}, None
    return {"settled": settled, "settled_by": "picture", "screenshot": shot.meta}, shot.b64


def add_screen(
    payload: dict[str, Any], name: str, mode: str, notes: _t.CallNotes, *, allow_device_file: bool = True, display: int | None = None
) -> tuple[dict[str, Any], str | None]:
    """(`payload` plus what the screen shows now, a base64 JPEG for `screenshot`). Only a cancel raises."""
    image = None
    try:
        if notes.adb_path is None or not notes.devices:
            fields: dict[str, Any] = {"settled": False, "observe_error": _error("no_device", "The call used no device.")}
        else:
            fields, image = _look(notes.adb_path, notes.devices[-1], mode, allow_device_file=allow_device_file)
    except _t.CallCancelled:
        raise
    except _t.UnsafeAdbServerError as exc:
        refused = _t.unsafe_server_error(exc)
        fields = {"settled": False, "observe_error": _error(refused["error"], refused["message"])}
    except _t.SafetyError:
        fields = {"settled": False, "observe_error": _error("adb_command_refused", _t.REFUSED_COMMAND_MESSAGE)}
    except Exception:  # noqa: BLE001 - the action succeeded, so its result must reach the client
        fields = {"settled": False, "observe_error": _error("observe_failed", "The screen could not be read.")}
    result = {**payload, "observed": mode, **fields}
    if "observe_error" not in fields and name in _NOTES_WHEN_OBSERVED:
        note = _NOTES_WHEN_OBSERVED[name]
        result.pop("note", None)
        if note:
            result["note"] = note
    if display:
        result["observe_note"] = f"The input went to display {display}, but the screen shown here is the default display."
    # A run of steps that stopped is observed too: its error keeps the failure guide it was tagged with.
    guide = getattr(payload, "failure_id", None)
    return (tag_payload(result, guide) if guide else result), image
