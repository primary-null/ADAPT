"""`adapt desktop verify`: measure where an app's window really is on the open desktop.

Read-only: it opens, moves, resizes and focuses nothing.
"""
from __future__ import annotations

import json
import re
from typing import Any

import typer

from adapt_adb import desktop
from adapt_adb import desktop_windows as windows
from adapt_adb.desktop_windows import Measured, Rect, Shell, describe
from adapt_adb.device_state import DetectionError
from adapt_adb.dex import DexError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
    query_failure_id,
    tagged,
)
from adapt_adb.progress import operation

FAILURES = {"unknown": "desktop.window_unknown", "unsettled": "desktop.window_unsettled", "wrong_display": "desktop.app_other_display",
            "clamped": "desktop.place_mismatch", "elsewhere": "desktop.place_mismatch", "fullscreen": "desktop.place_mismatch"}


def display_section(text: str, display: int) -> str:
    """One display's part of `dumpsys window displays`, or nothing."""
    parts = re.split(r"(?m)^ *Display: mDisplayId=(\d+)\b", text)
    return next((body for number, body in zip(parts[1::2], parts[2::2]) if int(number) == display), "")


def _owner(line: re.Match[str] | None, package: str, user: int | None) -> str:
    """Whose window or activity a focus line names: app, other, none or unknown. Never the other app's name."""
    if line is None:
        return "unknown"
    if line[1].strip() == "null":
        return "none"
    name = re.search(r" u(\d+) ([\w.]+)/", line[1])
    if name is None:
        return "unknown"
    return "app" if name[2] == package and user in (None, int(name[1])) else "other"


def read_focus(text: str, display: int, package: str, user: int | None) -> dict[str, Any]:
    """The keyboard focus, from `dumpsys window displays`, for an app on that display."""
    section = display_section(text, display)
    window = _owner(re.search(r"(?m)^ *mCurrentFocus=(.*)$", section), package, user)
    activity = _owner(re.search(r"(?m)^ *mFocusedApp=(.*)$", section), package, user)
    top = re.search(r"\bmTopFocusedDisplayId=(\d+)", text)
    focused = int(top[1]) if top else None
    has = None
    if window in ("other", "none") or focused not in (None, display):
        has = False
    elif window == "app" and focused == display:
        has = True
    return {"focused_display": focused, "display_window": window, "display_app": activity, "app_has_focus": has}


def covers(rect: Rect, section: str, bar: str) -> bool | None:
    """Whether the window overlaps a bar that is showing. None when the phone does not report the bar."""
    found = re.search(rf"(?m)^ *InsetsSource .*type={bar} frame=\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\] visible=(true|false)", section)
    if found is None:
        return None
    left, top, right, bottom = map(int, found.groups()[:4])
    return found[5] == "true" and max(left, rect[0]) < min(right, rect[2]) and max(top, rect[1]) < min(bottom, rect[3])


def _note(package: str, place: str | None, status: str, seen: Measured, focus: dict[str, Any]) -> str:
    if status == "wrong_display":
        where = "the phone's own screen" if seen.task.display == 0 else f"display {seen.task.display}"
        return f"{package} is open on {where}, not on the desktop."
    if status == "unsettled":
        return f"{package}'s window was still moving, so its place is not known."
    if status == "unknown":
        return f"The place of {package}'s window is not known. {seen.reason}"
    notes = []
    if seen.source == "display":
        notes.append("The app is full screen, so its size is the size of the display.")
    if status == "matched":
        notes.append(f"The window is where {place} should be.")
    elif status == "clamped":
        notes.append(f"The window is in the right position for {place}, but has another size.")
    elif status == "elsewhere":
        notes.append(f"The window is not where {place} should be.")
    elif status == "fullscreen":
        notes.append(f"It is not a window, so it is not placed {place}.")
    if seen.task.visible is False:
        notes.append("Android says the window is not visible now: it may be minimized or covered.")
    if seen.others:
        more = "another window" if seen.others == 1 else f"{seen.others} more windows"
        notes.append(f"The app has {more} on the desktop. This is the top one.")
    if focus["focused_display"] is None:
        notes.append("The phone does not say which display has the keyboard.")
    notes.append("Only the window's place was measured, not what the app shows in it.")
    return " ".join(notes)


@operation("Measuring the app's window")
def verify(name: str, *, place: str | None = None, serial: str | None = None) -> tuple[dict[str, Any], str | None]:
    """The report, and the failure ID when the window is not confirmed."""
    if place is not None:
        windows.check_place(place)
    target, shell, display = windows.one_desktop(serial)
    package = windows.find_app(shell, name).split("/")[0]
    seen = windows.measure(shell, display, package)
    if seen.status == "not_open":
        raise tagged(DetectionError(f"{package} is not open on the desktop or on the phone's own screen."), "desktop.app_not_open")
    return _report(target, shell, display, package, place, seen)


def _report(target: str, shell: Shell, display: dict[str, int], package: str, place: str | None,
            seen: Measured) -> tuple[dict[str, Any], str | None]:
    dump = shell(windows.WINDOWS)
    text = dump["value"] if dump["status"] == "observed" else ""
    section = display_section(text, display["id"])
    task, status = seen.task, seen.status
    rect = seen.bounds if status == "measured" else None
    area = windows.work_area(display, section) if place and section else None
    if status == "measured" and place:
        if area:
            status = windows.compare(place, area, seen)
        else:
            status, seen.read = "unknown", dump["status"]
            seen.reason = f"The phone does not describe the desktop, so ADAPT cannot tell where {place} is."
    focus = read_focus(text, task.display if task else display["id"], package, task.user if task else None)
    unit = display["dpi"] / 160
    report = {
        "schema_version": 1, "status": status, "serial": target, "app": package, "desktop": display,
        "app_display": task.display if task else None, "task": task.id if task else None, "user": task.user if task else None,
        "window_mode": task.mode if task else None, "visible": task.visible if task else None,
        "place": place, "requested_bounds": list(windows.bounds(place, area)) if area else None,
        "bounds": list(seen.bounds) if seen.bounds else None, "bounds_source": seen.source if seen.bounds else None,
        "content_bounds": list(task.content) if task and task.content else None,
        "size_dp": [round((rect[2] - rect[0]) / unit), round((rect[3] - rect[1]) / unit)] if rect else None,
        "inside_display": rect[0] >= 0 and rect[1] >= 0 and rect[2] <= display["width"] and rect[3] <= display["height"] if rect else None,
        "covers_status_bar": covers(rect, section, "statusBars") if rect else None,
        "covers_taskbar": covers(rect, section, "navigationBars") if rect else None,
        "other_windows": seen.others, "focus": focus, "note": _note(package, place, status, seen, focus)}
    failure = FAILURES.get(status)
    return report, query_failure_id(seen.read, failure) if status == "unknown" else failure


def _yes(value: bool | None) -> str:
    return "unknown" if value is None else "yes" if value else "no"


def human(report: dict[str, Any]) -> str:
    screen = report["desktop"]
    lines = [f"{report['app']}: {report['status'].replace('_', ' ')}",
             f"Desktop: display {screen['id']}, {screen['width']} x {screen['height']}, {screen['dpi']} dpi"]
    if report["task"] is not None:
        lines.append(f"App: display {report['app_display']}, task {report['task']}, "
                     f"Android user {'unknown' if report['user'] is None else report['user']}, {report['window_mode']}")
    if report["requested_bounds"]:
        lines.append(f"Requested: {describe(tuple(report['requested_bounds']))} ({report['place']})")
    if report["bounds"]:
        size = f" ({report['size_dp'][0]} x {report['size_dp'][1]} dp)" if report["size_dp"] else ""
        lines.append(f"Measured: {describe(tuple(report['bounds']))}{size}")
    if report["size_dp"]:
        lines.append(f"Inside the display: {_yes(report['inside_display'])}. Covers the status bar: "
                     f"{_yes(report['covers_status_bar'])}. Covers the taskbar: {_yes(report['covers_taskbar'])}.")
    if report["task"] is not None:
        focus = report["focus"]
        names = {"app": "this app", "other": "another app", "none": "nothing", "unknown": "unknown"}
        where = "unknown" if focus["focused_display"] is None else f"display {focus['focused_display']}"
        lines.append(f"Keyboard focus: {where}. This app has it: {_yes(focus['app_has_focus'])}. "
                     f"Focused on display {report['app_display']}: {names[focus['display_window']]}.")
    return "\n".join([*lines, report["note"]])


@desktop.desktop_app.command("verify")
def verify_command(name: str = typer.Argument(..., help="Package name, or a part of it that fits one app: chrome, youtube."),
                   place: str | None = typer.Option(None, "--place", help="Compare with left, right, full or center."),
                   serial: str | None = typer.Option(None, "--serial", "-s", help="Exact ADB target. Needed only when several desktops are open."),
                   json_output: bool = typer.Option(False, "--json", help="Emit one JSON report.")) -> None:
    """Measure where an app's window is on the open desktop. Changes nothing on the phone."""
    context = FailureContext.from_runtime(command=current_command())
    try:
        report, failure_id = verify(name, place=place, serial=serial)
    except (DetectionError, DexError) as exc:
        failure_id = classify(exc, area="desktop")
        if json_output:
            typer.echo(json.dumps(attach_failure({"status": "refused", "error": str(exc)}, failure_id, context)))
        else:
            typer.echo(f"Error: {exc}", err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        typer.echo(human(report))
        if failure_id:
            emit_failure(failure_id, context)
    if failure_id:
        raise typer.Exit(2)
