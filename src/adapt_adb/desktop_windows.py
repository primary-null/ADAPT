"""`adapt desktop app`: open an app as a window on a desktop that is already open, and place it.

Some phones show floating windows on the desktop without a title bar, so nothing on screen can move
them. Android's own `am` can open an app as a window and set its bounds; no setting is changed.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any

import typer

from adapt_adb import desktop
from adapt_adb.device_state import DetectionError, probe, scan
from adapt_adb.dex import DexError
from adapt_adb.failure_report import FailureContext, attach_failure, classify, current_command, emit_failure, tagged
from adapt_adb.progress import operation

FREEFORM_MODE = 5  # WindowConfiguration.WINDOWING_MODE_FREEFORM
PLACES = ("left", "right", "full", "center")
COMPONENT = re.compile(r"[A-Za-z][\w.]*/[\w.$]+")
DISPLAY = re.compile(r'DisplayInfo\{"scrcpy", displayId (\d+)\b.*?\breal (\d+) x (\d+)\b.*?\bdensity (\d+)')
STATUS_DP, TASKBAR_DP = 28, 64

Shell = Callable[[str], dict[str, Any]]


def _shell(serial: str) -> Shell:
    prefix = [str(desktop._adb(serial)), "-s", serial, "shell"]
    return lambda command: probe([*prefix, command])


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


def work_area(display: dict[str, int], insets: str) -> tuple[int, int, int, int]:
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


def bounds(place: str, area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    left, top, right, bottom = area
    middle = (left + right) // 2
    across, down = (right - left) // 6, (bottom - top) // 10
    return {"left": (left, top, middle, bottom), "right": (middle, top, right, bottom), "full": area,
            "center": (left + across, top + down, right - across, bottom - down)}[place]


def find_task(text: str, display: int, package: str) -> tuple[int, str] | None:
    """The app's top task on that display and its windowing mode, from `dumpsys activity activities`."""
    here, modes = False, {}
    for line in text.splitlines():
        if line.startswith("Display #"):
            here = line.startswith(f"Display #{display} ")
        elif here and (task := re.search(r"[*] Task[{]\S+ #(\d+) .*\bmode=([\w-]+)", line)):
            modes[task[1]] = task[2]
        # The task's own name can differ from the app's package, so its activities decide.
        elif here and (activity := re.search(r" u\d+ ([\w.]+)/\S+ t(\d+)[}]", line)) and activity[1] == package and activity[2] in modes:
            return int(activity[2]), modes[activity[2]]
    return None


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


@operation("Opening the app on the desktop")
def open_app(name: str, *, place: str = "center", serial: str | None = None, restart: bool = False) -> dict[str, Any]:
    if place not in PLACES:
        raise tagged(DetectionError(f"--place must be one of: {', '.join(PLACES)}."), "desktop.geometry_invalid")
    desktops = _open_desktops(serial)
    if not desktops:
        raise tagged(DetectionError("No desktop is open. Open one with adapt desktop open, then try again."), "desktop.not_open")
    if len(desktops) > 1:
        names = "\n".join(f"  {target}" for target, _, _ in desktops)
        raise tagged(DetectionError(f"More than one desktop is open:\n{names}\nChoose one with --serial, or close the others."), "device.multiple")
    target, shell, display = desktops[0]
    apps = shell("cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER")
    component = match_app(name, [line.strip() for line in (apps["value"] or "").splitlines() if COMPONENT.fullmatch(line.strip())])
    package = component.split("/")[0]
    started = shell(f"am start {'-S ' if restart else ''}--display {display['id']} --windowingMode {FREEFORM_MODE} -n '{component}'")
    task = _wait_for_task(shell, display["id"], package) if started["status"] == "observed" else None
    if task is None:
        raise tagged(DetectionError(f"{package} did not open on the desktop."), "desktop.app_refused")
    insets = shell(f"dumpsys window displays | sed -n '/mDisplayId={display['id']} /,/mDisplayId=[0-9]* (/p' | grep -E 'type=(statusBars|navigationBars) frame'")
    wanted = bounds(place, work_area(display, insets["value"] or ""))
    # Android 16 keeps an app that was already running full screen; only a restart makes it a window.
    resized = shell(f"am task resize {task[0]} {' '.join(map(str, wanted))} && echo placed")
    placed = resized["status"] == "observed" and resized["value"].endswith("placed")
    task = _wait_for_task(shell, display["id"], package) or task
    window = task[1] == "freeform"
    placed = placed and window
    note = (f"{package} is open on the desktop: {place}." if placed else
            f"{package} is open as a window, but the phone did not let ADAPT place it." if window else
            f"{package} is open, but fills the desktop. " + ("The phone did not make it a window." if restart else
            "To make it a window, add --restart. That closes the app first, so save your work in it."))
    return {"schema_version": 1, "status": "opened", "serial": target, "app": package, "display": display["id"], "task": task[0],
            "window": window, "place": place if placed else None, "bounds": list(wanted) if placed else None, "note": note}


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
