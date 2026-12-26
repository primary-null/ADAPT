"""`adapt desktop app`: open an app as a window on a desktop that is already open, and place it.

Some phones show floating windows on the desktop without a title bar, so nothing on screen can move
them. Android's own `am` can open an app as a window and set its bounds; no setting is changed.
The report gives the window's place as measured afterwards, never only the place that was asked for.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import typer

from adapt_adb import desktop
from adapt_adb.device_state import DetectionError, probe, scan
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
from adapt_adb.safety import validate_adb_args

FREEFORM_MODE = 5  # WindowConfiguration.WINDOWING_MODE_FREEFORM
PLACES = ("left", "right", "full", "center")
COMPONENT = re.compile(r"[A-Za-z][\w.]*/[\w.$]+")
DISPLAY = re.compile(r'DisplayInfo\{"scrcpy", displayId (\d+)\b.*?\breal (\d+) x (\d+)\b.*?\bdensity (\d+)')
STATUS_DP, TASKBAR_DP = 28, 64
ACTIVITIES, WINDOWS = "dumpsys activity activities", "dumpsys window displays"
MAX_DUMP_BYTES = 8 * 1024**2
SETTLE_SECONDS = 0.5
TOLERANCE = 4  # pixels
RECT = r"Rect\((-?\d+), (-?\d+) - (-?\d+), (-?\d+)\)"

Shell = Callable[[str], dict[str, Any]]
Rect = tuple[int, int, int, int]


def _dump(args: list[str]) -> dict[str, Any]:
    """Read one whole dump. It is longer than `probe` accepts and can hold app labels in any script."""
    validate_adb_args(args[1:])
    try:
        result = subprocess.run(args, capture_output=True, check=False, timeout=15)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "value": None}
    except OSError:
        return {"status": "unavailable", "value": None}
    text = result.stdout.decode("utf-8", "replace")
    if re.search(r"permission deni|securityexception", result.stderr.decode("utf-8", "replace") + text[:500], re.IGNORECASE):
        return {"status": "denied", "value": None}
    if result.returncode != 0:
        return {"status": "failed", "value": None}
    if len(result.stdout) > MAX_DUMP_BYTES:
        return {"status": "malformed", "value": None}
    return {"status": "observed" if text.strip() else "missing", "value": text}


def _shell(serial: str) -> Shell:
    prefix = [str(desktop._adb(serial)), "-s", serial, "shell"]
    return lambda command: (_dump if command in (ACTIVITIES, WINDOWS) else probe)([*prefix, command])


def find_displays(text: str) -> list[dict[str, int]]:
    """The virtual displays scrcpy made, from `dumpsys display`, once each."""
    found = {}
    for match in DISPLAY.finditer(text):
        display, width, height, dpi = map(int, match.groups())
        found[display] = {"id": display, "width": width, "height": height, "dpi": dpi}
    return list(found.values())


def match_app(wanted: str, components: list[str]) -> str:
    """The launcher component for a package name, or for part of one that fits a single app."""
    key = re.sub(r"[^a-z0-9._]", "", wanted.casefold())
    packages: dict[str, str] = {}
    for component in components:
        packages.setdefault(component.split("/")[0], component)
    for fits in (lambda p: p == key, lambda p: p.rsplit(".", 1)[-1] == key, lambda p: key in p):
        hits = [package for package in packages if key and fits(package.casefold())]
        if len(hits) == 1:
            return packages[hits[0]]
        if hits:
            names = "\n".join(f"  {package}" for package in sorted(hits)[:12])
            raise tagged(DetectionError(f"More than one app fits {wanted!r}:\n{names}\nUse the full name of the one you want."), "app.package_invalid")
    raise tagged(DetectionError(f"No app on the phone has a package name containing {wanted!r}."), "desktop.app_not_found")


def work_area(display: dict[str, int], insets: str) -> Rect:
    """What the status bar and the taskbar leave free."""
    unit = display["dpi"] / 160
    height = display["height"]
    top, bottom = round(STATUS_DP * unit), round(TASKBAR_DP * unit)
    status = re.search(r"type=statusBars frame=\[0,0\]\[\d+,(\d+)\]", insets)
    taskbar = re.search(r"type=navigationBars frame=\[0,(\d+)\]\[\d+,(\d+)\]", insets)
    if status and int(status[1]) < height // 4:
        top = int(status[1])
    # A taskbar that can hide reports only a thin strip, but still covers its full height when shown.
    if taskbar and int(taskbar[2]) == height and 48 * unit <= height - int(taskbar[1]) < height // 4:
        bottom = height - int(taskbar[1])
    return 0, top, display["width"], height - bottom


def bounds(place: str, area: Rect) -> Rect:
    left, top, right, bottom = area
    middle = (left + right) // 2
    across, down = (right - left) // 6, (bottom - top) // 10
    return {"left": (left, top, middle, bottom), "right": (middle, top, right, bottom), "full": area,
            "center": (left + across, top + down, right - across, bottom - down)}[place]


@dataclass
class Task:
    """One task from `dumpsys activity activities`."""
    display: int
    id: int
    user: int | None
    mode: str
    visible: bool | None
    bounds: Rect | None = None  # the task's own mBounds
    content: Rect | None = None  # what its activities cover together
    packages: set[str] = field(default_factory=set)


def _around(a: Rect | None, b: Rect) -> Rect:
    return b if a is None else (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def read_tasks(text: str) -> tuple[set[int], list[Task]]:
    """The displays in `dumpsys activity activities`, and their tasks from top to bottom."""
    displays: set[int] = set()
    tasks: dict[int, Task] = {}
    display = indent = 0
    current = activity = None
    for line in text.splitlines():
        if header := re.match(r"Display #(\d+) ", line):
            display, current, activity = int(header[1]), None, None
            displays.add(display)
        elif not displays:
            continue
        elif task := re.match(r"( *)[*] Task[{]\S+ #(\d+) .*\bmode=([\w-]+)", line):
            indent, activity, current = len(task[1]), None, None
            # The dump lists every task a second time, without its activities. The first entry counts.
            if int(task[2]) not in tasks:
                user, visible = re.search(r" U=(\d+)", line), re.search(r" visible=(true|false)", line)
                current = tasks[int(task[2])] = Task(display, int(task[2]), int(user[1]) if user else None, task[3],
                                                     visible[1] == "true" if visible else None)
        # The task's own name can differ from the app's package, so its activities decide.
        elif hist := re.match(r" *[*] Hist .* u\d+ ([\w.]+)/\S+ t(\d+)[}]", line):
            activity = tasks.get(int(hist[2]))
            if activity:
                activity.packages.add(hist[1])
        # Activities side by side have an mBounds of their own, further to the right.
        elif current and (own := re.fullmatch(rf" {{{indent + 2}}}mBounds={RECT}\s*", line)):
            current.bounds = tuple(map(int, own.groups()))
        elif activity and (shown := re.match(rf" *CurrentConfiguration=.*?\bwinConfig=[{{] *mBounds={RECT}", line)):
            activity.content = _around(activity.content, tuple(map(int, shown.groups())))
            activity = None
    return displays, list(tasks.values())


def find_task(text: str, display: int, package: str) -> tuple[int, str] | None:
    """The app's top task on that display and its windowing mode, from `dumpsys activity activities`."""
    return next(((t.id, t.mode) for t in read_tasks(text)[1] if t.display == display and package in t.packages), None)


@dataclass
class Measured:
    """Where an app's window really is. `status` is measured, unsettled, unknown, wrong_display or not_open."""
    status: str
    reason: str | None = None  # why it is unknown
    task: Task | None = None
    bounds: Rect | None = None
    source: str | None = None  # "task", "activity" when Android made the window larger, or "display" for a full-screen app
    others: int = 0  # more windows of the app on the same desktop
    read: str = "observed"  # how the phone answered


def measure(shell: Shell, display: dict[str, int], package: str, *, task: int | None = None, samples: int = 2) -> Measured:
    """Read the app's window until two samples in a row agree. Changes nothing on the phone."""
    before, found = None, None
    for number in range(samples):
        if number:
            time.sleep(SETTLE_SECONDS)
        dump = shell(ACTIVITIES)
        displays, tasks = read_tasks(dump["value"] or "")
        if dump["status"] != "observed":
            return Measured("unknown", "The phone did not give its list of windows.", read=dump["status"])
        if display["id"] not in displays:
            return Measured("unknown", "The phone's list of windows does not show the desktop. It may have been closed.")
        mine = [t for t in tasks if package in t.packages and task in (None, t.id)]
        here = [t for t in mine if t.display == display["id"]]
        found = next(iter(here or mine), None)
        now = found and (found.display, found.id, found.user, found.mode, found.bounds, found.content)
        if number and now == before:
            break
        before = now
    else:
        return Measured("unsettled", task=found, others=max(len(here) - 1, 0))
    if found is None:
        return Measured("not_open")
    if not here:
        return Measured("wrong_display", task=found, bounds=None if found.mode == "fullscreen" else found.bounds, source="task")
    result = Measured("measured", task=found, bounds=found.bounds, source="task", others=len(here) - 1)
    if found.mode == "fullscreen":
        # A full-screen task can still list the bounds of its last window. They don't apply.
        result.bounds, result.source = (0, 0, display["width"], display["height"]), "display"
    elif found.bounds is None:
        result.status, result.source, result.reason = "unknown", None, "The phone does not say where the app's window is."
    elif found.content and not near(found.bounds, found.content) and near(_around(found.bounds, found.content), found.content):
        # mBounds is what was asked of the task. An app that needs more room gets it, and its activity has the real size.
        result.bounds, result.source = found.content, "activity"
    elif found.content and not near(_around(found.bounds, found.content), found.bounds):
        result.status, result.reason = "unknown", (f"The phone gives two sizes for the window: {describe(found.bounds)}, "
                                                   f"but the app covers {describe(found.content)}.")
    return result


def near(a: Rect, b: Rect) -> bool:
    return all(abs(x - y) <= TOLERANCE for x, y in zip(a, b))


def describe(rect: Rect) -> str:
    left, top, right, bottom = rect
    return f"{right - left} x {bottom - top} at {left}, {top}"


def compare(place: str, area: Rect, measured: Measured) -> str:
    """matched, clamped (right position, another size), elsewhere or fullscreen."""
    wanted, seen = bounds(place, area), measured.bounds
    if measured.source == "display":
        return "fullscreen"
    if near(seen, wanted):
        return "matched"
    if any(near(seen, bounds(other, area)) for other in PLACES):
        return "elsewhere"

    def same(*pairs: tuple[float, float]) -> bool:
        return all(abs(a - b) <= TOLERANCE for a, b in pairs)

    top = (seen[1], wanted[1])
    resized = not same((seen[2] - seen[0], wanted[2] - wanted[0]), (seen[3] - seen[1], wanted[3] - wanted[1]))
    anchored = (same((seen[0], wanted[0]), top) or place == "right" and same((seen[2], wanted[2]), top)
                or place == "center" and same(((seen[0] + seen[2]) / 2, (wanted[0] + wanted[2]) / 2),
                                              ((seen[1] + seen[3]) / 2, (wanted[1] + wanted[3]) / 2)))
    return "clamped" if resized and anchored else "elsewhere"


def _wait_for_task(shell: Shell, display: int, package: str) -> tuple[int, str] | None:
    for _ in range(10):
        tasks = shell("dumpsys activity activities | grep -E '^Display #|^ *[*] (Task[{]|Hist )'")
        if task := find_task(tasks["value"] or "", display, package):
            return task
        time.sleep(0.3)
    return None


def _open_desktops(serial: str | None) -> list[tuple[str, Shell, dict[str, int]]]:
    if serial is None:
        report = scan(transport="adb")["transports"]["adb"]
        serials = [d["serial"] for d in report["devices"] if d["state"] == "device"]
    else:
        serials = [serial]
    found: list[tuple[str, Shell, dict[str, int]]] = []
    seen = set()
    for target in sorted(serials, key=lambda s: ("_adb-tls-connect" in s or ":" in s, s)):  # a cable comes first
        shell = _shell(target)
        displays = find_displays(shell("dumpsys display | grep 'DisplayInfo{\"scrcpy\"'")["value"] or "")
        identity = (shell("getprop ro.serialno")["value"] or target) if displays else target
        if identity not in seen:
            seen.add(identity)
            found += [(target, shell, display) for display in displays]
    return found


def one_desktop(serial: str | None) -> tuple[str, Shell, dict[str, int]]:
    desktops = _open_desktops(serial)
    if not desktops:
        raise tagged(DetectionError("No desktop is open. Open one with adapt desktop open, then try again."), "desktop.not_open")
    if len(desktops) > 1:
        names = "\n".join(f"  {target}" for target, _, _ in desktops)
        raise tagged(DetectionError(f"More than one desktop is open:\n{names}\nChoose one with --serial, or close the others."), "device.multiple")
    return desktops[0]


def find_app(shell: Shell, name: str) -> str:
    """The launcher component of the one app that fits the name."""
    apps = shell("cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER")
    if apps["status"] != "observed":
        raise tagged(DetectionError("The phone did not give its list of apps."), query_failure_id(apps["status"], "desktop.window_unknown"))
    return match_app(name, [line.strip() for line in apps["value"].splitlines() if COMPONENT.fullmatch(line.strip())])


def check_place(place: str) -> None:
    if place not in PLACES:
        raise tagged(DetectionError(f"--place must be one of: {', '.join(PLACES)}."), "desktop.geometry_invalid")


@operation("Opening the app on the desktop")
def open_app(name: str, *, place: str = "center", serial: str | None = None, restart: bool = False) -> dict[str, Any]:
    check_place(place)
    target, shell, display = one_desktop(serial)
    component = find_app(shell, name)
    package = component.split("/")[0]
    started = shell(f"am start {'-S ' if restart else ''}--display {display['id']} --windowingMode {FREEFORM_MODE} -n '{component}'")
    task = _wait_for_task(shell, display["id"], package) if started["status"] == "observed" else None
    if task is None:
        raise tagged(DetectionError(f"{package} did not open on the desktop."), "desktop.app_refused")
    insets = shell(f"dumpsys window displays | sed -n '/mDisplayId={display['id']} /,/mDisplayId=[0-9]* (/p' | grep -E 'type=(statusBars|navigationBars) frame'")
    area = work_area(display, insets["value"] or "")
    wanted = bounds(place, area)
    # Android 16 keeps an app that was already running full screen; only a restart makes it a window.
    resized = shell(f"am task resize {task[0]} {' '.join(map(str, wanted))} && echo placed")
    accepted = resized["status"] == "observed" and resized["value"].endswith("placed")
    seen = measure(shell, display, package, task=task[0], samples=6)
    known = seen.status == "measured"
    outcome = compare(place, area, seen) if known else "unknown"
    window = seen.task.mode == "freeform" if known else None
    placed = outcome == "matched" if known else None
    if not known:
        note = f"{package} was opened, but ADAPT could not measure its window, so its place is not known. " + (
            seen.reason or {"unsettled": "The window was still moving.", "wrong_display": "It is now on another screen."}.get(
                seen.status, "It is no longer open."))
    elif placed:
        note = f"{package} is open on the desktop: {place}."
    elif outcome == "fullscreen":
        note = f"{package} is open, but fills the desktop. " + (
            "The phone did not make it a window." if restart else
            "To make it a window, add --restart. That closes the app first, so save your work in it.")
    elif not accepted:
        note = f"{package} is open as a window, but the phone did not let ADAPT place it. It is {describe(seen.bounds)}."
    else:
        note = (f"{package} is open as a window, but Android chose another {'size' if outcome == 'clamped' else 'place'}: "
                f"{describe(seen.bounds)} instead of {describe(wanted)}.")
    return {"schema_version": 1, "status": "opened", "serial": target, "app": package, "display": display["id"], "task": task[0],
            "window": window, "place": place if placed else None, "placed": placed, "requested_bounds": list(wanted),
            "bounds": list(seen.bounds) if known else None, "note": note}


@desktop.desktop_app.command("app")
def app_command(name: str = typer.Argument(..., help="Package name, or a part of it that fits one app: chrome, youtube."),
                place: str = typer.Option("center", "--place", help="left, right, full or center."),
                serial: str | None = typer.Option(None, "--serial", "-s", help="Exact ADB target. Needed only when several desktops are open."),
                restart: bool = typer.Option(False, "--restart", help="Close the app first. Needed when an open app fills the desktop."),
                json_output: bool = typer.Option(False, "--json", help="Emit one JSON report.")) -> None:
    """Open an app as a window on the open desktop, or move its window: left, right, full or center."""
    context = FailureContext.from_runtime(command=current_command())
    try:
        report = open_app(name, place=place, serial=serial, restart=restart)
    except (DetectionError, DexError) as exc:
        failure_id = classify(exc, area="desktop")
        if json_output:
            typer.echo(json.dumps(attach_failure({"status": "refused", "error": str(exc)}, failure_id, context)))
        else:
            typer.echo(f"Error: {exc}", err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(report, indent=2) if json_output else report["note"])
