"""`adapt desktop test`: run an app at several sizes on a temporary desktop and check one live resize.

Android's activity manager opens and resizes the window. Only the measured window goes into a picture.
https://developer.android.com/tools/adb#am
https://github.com/Genymobile/scrcpy/blob/master/doc/virtual_display.md
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer

from adapt_adb import (
    desktop,
    desktop_open,
    desktop_shots,
    desktop_steps,
    desktop_verify,
    dev_options,
    dex,
    flow_matrix,
    mirror,
    rapid,
    resilience,
    trial_run,
)
from adapt_adb import desktop_windows as windows
from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.desktop_windows import Rect, Shell
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    query_failure_id,
    tagged,
)
from adapt_adb.flow import MAX_TIMEOUT_S, run_steps
from adapt_adb.progress import operation
from adapt_adb.trial_run import Phone

DEFAULT_SIZES = "left,right,center,full"
EXIT_CODES = {"passed": 0, "check_by_eye": 0, "failed": 1, "incomplete": 2, "refused": 2, "cancelled": 130}
ERRORS = (ValueError, RuntimeError, OSError, subprocess.SubprocessError, ImportError)
POLL_S = 0.4


class _Unfinished(dev.DevelopmentError):
    """The phone did not give what a check needs, so that check proves nothing."""

    failure_id = "desktop.test_incomplete"


def _checked(serial: str, package: str, output: Path, flow: Path | None, sizes: str) -> tuple[dict[str, Any], list[dict]]:
    validate_target(serial)
    dev.validate_package(package)
    places = [part.strip() for part in sizes.split(",", 4)]
    if any(place not in windows.PLACES for place in places) or len(set(places)) != len(places):
        raise tagged(dev.DevelopmentError("Choose left, right, center or full once each, separated by commas."),
                     "desktop.geometry_invalid")
    if output.exists() or output.is_symlink():
        raise tagged(dev.DevelopmentError("Choose a new output folder. That path already exists."), "host.os_error")
    name, steps = None, []
    if flow is not None:
        name, steps = rapid._load_journey(flow, package, serial)
        desktop_steps.check(steps, package)
    report = {"schema_version": 1, "serial": serial, "package": package, "output": str(output),
              "flow": clean_device_text(name, 120) or None, "requested_sizes": places, "sizes": [], "resize": None,
              "overview": None, "cleanup": {"status": "not_needed"}, "mutations": []}
    return report, steps


def _shell(session: dev.Session) -> Shell:
    def call(command: str) -> dict[str, Any]:
        answer = session.query(["shell", command])
        return {"status": answer["status"], "value": answer["text"]}

    return call


def _read(shell: Shell, command: str, problem: str) -> str:
    result = shell(command)
    if result["status"] != "observed" or not isinstance(result["value"], str):
        raise tagged(dev.DevelopmentError(problem), query_failure_id(result["status"], "device.command_failed"))
    return result["value"]


def _displays(shell: Shell) -> dict[int, dict[str, Any]]:
    problem = "ADAPT could not read the phone's list of displays."
    found = dex.parse_logical_displays(_read(shell, "dumpsys display", problem))
    items = {item["id"]: item for item in found["items"]}
    if found["status"] != "observed" or 0 not in items or any(not item["name"] for item in items.values()):
        raise tagged(dev.DevelopmentError(problem), "desktop.inspect_partial")
    return items


def _prepare(phone: Phone, shell: Shell, package: str) -> tuple[list[str], str, set[int]]:
    plan = desktop_open.open_desktop(serial=phone.serial, size="1080p", dpi=160, dry_run=True, sound=False, files=False)
    policy = _read(shell, "dumpsys window policy", "ADAPT could not check the lock screen.")
    if set(re.findall(r"(?m)^\s*showing=(true|false)\s*$", policy)) != {"false"}:
        raise tagged(dev.DevelopmentError("ADAPT could not confirm that the phone is unlocked. Unlock it and try again."),
                     "desktop.device_locked")
    rapid._read_app(phone.serial, package, phone.identity.android_user)
    component = windows.find_app(shell, package)
    if component.split("/")[0] != package:
        raise tagged(dev.DevelopmentError("ADAPT could not find this app's launcher."), "desktop.app_not_found")
    displays = _displays(shell)
    if any(item["name"] == "scrcpy" for item in displays.values()):
        raise tagged(dev.DevelopmentError("A scrcpy desktop is already open. Close it before running the test."), "device.busy")
    name = clean_device_text(plan["device"].split(" (")[0], 80)
    argv = [plan["argv"][0], "-s", phone.serial, "--new-display=1920x1080/160", "--no-audio", "--no-control",
            "--window-title", f"ADAPT Desktop Test - {name}"]
    if "--vd-desktop-mode" in plan["argv"]:
        argv.append("--vd-desktop-mode")
    return argv, component, set(displays)


def _wait_display(shell: Shell, previous: set[int], child: subprocess.Popen[bytes]) -> dict[str, int]:
    for _ in range(20):
        if child.poll() is not None:
            break
        added = [item for key, item in _displays(shell).items() if key not in previous and item["name"] == "scrcpy"]
        if len(added) > 1:
            break
        if added and added[0]["resolution"] == {"width": 1920, "height": 1080} and added[0]["density_dpi"] == 160:
            return {"id": added[0]["id"], "width": 1920, "height": 1080, "dpi": 160}
        time.sleep(POLL_S)
    raise tagged(dev.DevelopmentError("ADAPT could not identify its new desktop."), "desktop.no_window")


def _close_window(child: subprocess.Popen[bytes]) -> None:
    if os.name != "nt":
        child.terminate()
        return
    # terminate() on Windows kills immediately. Ask only this process's windows to close first.
    from ctypes import wintypes

    user = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def close(hwnd: int, _: int) -> bool:
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner))
        if owner.value == child.pid:
            user.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
        return True

    user.EnumWindows(close, 0)


def _stop(child: subprocess.Popen[bytes]) -> bool:
    for stop in (_close_window, lambda process: process.kill()):
        if child.poll() is not None:
            return True
        try:
            stop(child)
            child.wait(timeout=3)
            return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return child.poll() is not None


def _force_stop(shell: Shell, user: int, package: str) -> bool:
    answer = shell(f"am force-stop --user {user} {package}")
    return answer["status"] == "observed" and answer["value"] == ""


def _cleanup(shell: Shell, phone: Phone, child: subprocess.Popen[bytes], report: dict[str, Any]) -> None:
    cleanup = report["cleanup"] = {"app_stopped": False, "process_ended": False, "display_gone": False}
    problems = []
    try:
        cleanup["app_stopped"] = _force_stop(shell, phone.identity.android_user, report["package"])
    except ERRORS:
        pass
    if not cleanup["app_stopped"]:
        problems.append("ADAPT could not confirm the app stopped. Open its App info on the phone and tap Force stop.")
    try:
        cleanup["process_ended"] = _stop(child)
    except ERRORS:
        pass
    if not cleanup["process_ended"]:
        problems.append("Close the ADAPT Desktop Test window on your computer.")
    try:
        for _ in range(12):
            displays = _displays(shell)
            display = report.get("display")
            if display not in displays and (display is not None or all(item["name"] != "scrcpy" for item in displays.values())):
                cleanup["display_gone"] = True
                break
            time.sleep(POLL_S)
    except ERRORS:
        pass
    if not cleanup["display_gone"]:
        problems.append("ADAPT could not confirm the desktop closed. Reconnect the phone and run adapt desktop inspect "
                        f"-s {report['serial']} to check its displays.")
    cleanup.update(status="incomplete" if problems else "confirmed", problems=problems)


@dataclass
class _Desktop:
    phone: Phone
    shell: Shell
    package: str
    component: str
    display: dict[str, int]
    area: Rect
    surface: str
    output: Path


def _content(desk: _Desktop) -> set[str] | None:
    """Only the app's own labels. Keep counts in the report, never the text itself."""
    deadline = time.monotonic() + resilience.WAIT_S
    for _ in range(8):
        screen = desktop_steps.read(desk.phone.adb, desk.phone.serial, desk.display["id"])
        owners = {w["index"] for w in screen.get("windows", [])[:100] if w.get("package") == desk.package}
        nodes = [node for node in screen.get("nodes", [])[:500] if node.get("window") in owners]
        if nodes and "error" not in screen:
            return {value for node in nodes if (value := clean_device_text(node.get("text"), 500))}
        if time.monotonic() + POLL_S >= deadline or screen.get("error") not in (None, "ui_dump_failed", "ui_dump_no_window"):
            break
        time.sleep(POLL_S)
    return None


def _resize_task(shell: Shell, task: int, rect: Rect) -> None:
    _read(shell, f"am task resize {task} {' '.join(map(str, rect))}", "The phone did not accept the resize request.")


def _measure(desk: _Desktop, task: int) -> Rect:
    seen = windows.measure(desk.shell, desk.display, desk.package, task=task, samples=6)
    if (seen.status != "measured" or not seen.bounds or seen.task.visible is not True
            or seen.task.user != desk.phone.identity.android_user):
        raise tagged(dev.DevelopmentError("ADAPT could not measure a visible window for your app."), "desktop.window_unknown")
    return seen.bounds


def _picture(desk: _Desktop, bounds: Rect, name: str) -> dict[str, Any]:
    return desktop_shots.save(desk.phone.adb, desk.phone.serial, desk.surface, bounds, desk.output / f"{name}.png")


def _flow(desk: _Desktop, steps: list[dict]) -> dict[str, Any]:
    result = run_steps(steps, desktop_steps.caller(desk.display["id"], desk.package),
                       device=desk.phone.serial, timeout_s=MAX_TIMEOUT_S)
    outcome = {key: result[key] for key in ("status", "steps_run", "steps_total", "duration_ms")}
    outcome["reason"] = clean_device_text(result["reason"], 300) or None
    failed = result["failed_step"]
    outcome["failed_step"] = None if failed is None else {
        "step": failed["index"] + 1, "tool": failed["tool"], "label": clean_device_text(failed["label"], 80) or None, "error": clean_device_text(failed["error"].get("error"), 80)}
    return outcome


def _why(flow: dict[str, Any]) -> str:
    failed, reason = flow["failed_step"], flow["reason"] or "The flow did not finish."
    if failed is None:
        return reason
    if failed["tool"] == "ui_wait" and failed["error"] in (None, "step_failed", ""):
        reason = "What this step waits for did not happen in time."
    return f"Step {failed['step']}{' (' + failed['label'] + ')' if failed['label'] else ''}: {reason}"


def _at_size(desk: _Desktop, row: dict[str, Any], steps: list[dict]) -> int | None:
    phone, shell, package = desk.phone, desk.shell, desk.package
    display, place = desk.display["id"], row["size"]
    wanted = windows.bounds(place, desk.area)
    row["requested_bounds"] = list(wanted)
    mark = rapid.call_step_tool("log_mark", {"device": phone.serial}).get("mark")
    task = None
    try:
        if _displays(shell).get(display, {}).get("name") != "scrcpy":
            raise _Unfinished("The test desktop was no longer open.")
        if not _force_stop(shell, phone.identity.android_user, package):
            raise _Unfinished("ADAPT could not confirm the app stopped.")
        _read(shell, f"am start --display {display} --windowingMode {windows.FREEFORM_MODE} -n '{desk.component}'",
              "The phone could not open your app on the desktop.")
        found = windows._wait_for_task(shell, display, package)
        if not found:
            raise _Unfinished("Your app did not open on the desktop.")
        task = found[0]
        _resize_task(shell, task, wanted)
        bounds = _measure(desk, task)
        row.update(bounds=list(bounds), placed=windows.near(wanted, bounds), task=task)
        content = _content(desk)
        shot = _picture(desk, bounds, place)
        row.update(picture=str(shot["path"]), blank=shot["blank"])
        if content is None:
            raise _Unfinished("ADAPT could not read any content in your app's window.")
        if steps:
            row["flow"] = _flow(desk, steps)
            if row["flow"]["status"] == "cancelled":
                raise KeyboardInterrupt
            after = _picture(desk, _measure(desk, task), f"{place}-after")
            row.update(picture_after=str(after["path"]), blank=row["blank"] or after["blank"])
        if steps and row["flow"]["status"] != "passed":
            failed = row["flow"]["failed_step"]
            error = failed["error"] if failed else ""
            status = "failed" if row["flow"]["status"] == "failed" else "incomplete"
            if error.startswith(("adb_", "display_", "ui_dump_", "internal_error", "device_")):
                status = "incomplete"
            row.update(status=status, reason=_why(row["flow"]))
        elif row["blank"]:
            row.update(status="check_by_eye", reason="The picture looks blank. Check it by eye.")
        else:
            row.update(status="passed", reason=None if row["placed"] else "Android chose a different size or position.")
    except ERRORS as exc:
        row.update(status="incomplete", reason=clean_device_text(exc, 300))
    row["crash"] = rapid._new_crash(phone.adb, phone.serial, package, mark)
    kind = row["crash"]["kind"]
    if kind in {"java_crash", "native_crash", "anr"}:
        row.update(status="failed", reason="Your app crashed or froze.")
    elif kind != "none_found" and row["status"] in {"passed", "check_by_eye"}:
        row.update(status="incomplete", reason="ADAPT could not check for crashes.")
    return task


def _top(desk: _Desktop, task: int) -> resilience.Activity | None:
    dump = _read(desk.shell, windows.ACTIVITIES, "ADAPT could not read your app's activities.")
    displays, tasks = windows.read_tasks(dump)
    display = desk.display["id"]
    if display not in displays or not any(t.display == display and t.packages for t in tasks):
        raise _Unfinished("ADAPT could not read the desktop's tasks.")
    here = next((t for t in tasks if t.display == display and t.id == task), None)
    if here is None or (here.packages and desk.package not in here.packages):
        return None
    records = resilience.parse_activities(dump, desk.package, desk.phone.identity.android_user).records
    top = next((item for item in records if item.task == task), None)
    if top is None or top.pid is None or top.pid < 1:
        raise _Unfinished("The phone did not identify your app's activity and process.")
    return top


def _dimensions(rect: Rect) -> tuple[int, int]:
    return rect[2] - rect[0], rect[3] - rect[1]


def _resize(desk: _Desktop, task: int) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "incomplete", "picture": None}
    try:
        original = _measure(desk, task)
        before = _top(desk, task)
        if before is None:
            raise _Unfinished("Your app was no longer open before the resize.")
        labels = _content(desk)
        place = "full" if _dimensions(original)[0] < desk.display["width"] * 0.8 else "left"
        wanted = windows.bounds(place, desk.area)
        result.update(before_bounds=list(original), requested_bounds=list(wanted), activity=clean_device_text(before.name),
                      pid=before.pid, texts_before=len(labels) if labels is not None else None)
        _resize_task(desk.shell, task, wanted)
        time.sleep(windows.SETTLE_SECONDS)
        remaining = _content(desk)
        after = _top(desk, task)
        result.update(activity_after=clean_device_text(after.name) if after else None, pid_after=after.pid if after else None)
        if after is None or after.name != before.name or after.pid != before.pid:
            return {**result, "status": "failed", "reason": "Your app lost its place when the window changed size."}
        bounds = _measure(desk, task)
        shot = _picture(desk, bounds, "resize")
        result.update(bounds=list(bounds), picture=str(shot["path"]), blank=shot["blank"])
        if labels is None or remaining is None:
            return {**result, "reason": "ADAPT could not read the app before and after the resize."}
        result["texts_kept"] = len(labels & remaining)
        if _dimensions(bounds) == _dimensions(original):
            return {**result, "status": "check_by_eye", "reason": "Android kept the window at the same size."}
        if result["texts_kept"] * 2 < len(labels) or shot["blank"]:
            return {**result, "status": "check_by_eye", "reason": "The layout changed. Compare the pictures by eye."}
        return {**result, "status": "passed", "reason": "Your app kept its place."}
    except ERRORS as exc:
        return {**result, "reason": clean_device_text(exc, 300)}


def _exercise(phone: Phone, shell: Shell, previous: set[int], child: subprocess.Popen[bytes], component: str,
              report: dict[str, Any], steps: list[dict]) -> dict[str, Any]:
    display = _wait_display(shell, previous, child)
    report["display"] = display["id"]
    surface = desktop_shots.surface_id(shell, display["id"])
    dump = _read(shell, windows.WINDOWS, "The phone did not describe its desktop.")
    section = desktop_verify.display_section(dump, display["id"])
    if not section:
        raise _Unfinished("The phone did not describe the new display.")
    desk = _Desktop(phone, shell, report["package"], component, display, windows.work_area(display, section),
                    surface, Path(report["output"]))
    task = None
    for row in report["sizes"]:
        if child.poll() is not None:
            raise _Unfinished("The test desktop closed early.")
        row.update(status="incomplete", reason="The test stopped before this size finished.")
        task = _at_size(desk, row, steps)
    if task is not None:
        report["resize"] = _resize(desk, task)
    return {"status": "finished"}


def _finish(report: dict[str, Any], status: str, summary: str) -> dict[str, Any]:
    return {**report, "status": status, "exit_code": EXIT_CODES[status], "summary": summary}


def _run(phone: Phone, shell: Shell, report: dict[str, Any], steps: list[dict],
         argv: list[str], component: str, previous: set[int]) -> dict[str, Any]:
    report["sizes"] = [{"size": place, "requested_bounds": None, "bounds": None, "placed": None, "picture": None,
                        "picture_after": None, "blank": None, "flow": None, "crash": None, "status": "not_run", "reason": None}
                       for place in report["requested_sizes"]]
    report["resize"] = {"status": "incomplete", "reason": "The last window was not available for a resize."}

    def exercise() -> dict[str, Any]:
        try:
            return _exercise(phone, shell, previous, child, component, report, steps)
        except ERRORS as exc:
            return {"status": "error", "reason": clean_device_text(exc, 500)}

    with trial_run._CtrlC() as ctrl:
        child = mirror.launch_process(argv, phone.adb)
        try:
            report["mutations"].append("Started scrcpy for the test desktop.")
            result = ctrl.stoppable(exercise)
        finally:
            _cleanup(shell, phone, child, report)
            report["mutations"].append("Requested that Android stop the app.")
            if any(row["flow"] for row in report["sizes"]):
                report["mutations"].append("Ran flow steps in the app.")
    if ctrl.count:
        raise KeyboardInterrupt
    if result["status"] == "error":
        return _finish(report, "incomplete", result["reason"])
    shots = [(row["size"], Path(row["picture"])) for row in report["sizes"] if row["picture"]]
    if shots:
        report["overview"] = str(desktop_shots.sheet(shots, Path(report["output"]) / "overview.png"))
    states = {row["status"] for row in [*report["sizes"], report["resize"]]}
    if report["cleanup"]["status"] != "confirmed":
        return _finish(report, "incomplete", "ADAPT could not confirm all the cleanup steps.")
    if "failed" in states:
        return _finish(report, "failed", "Your app failed a desktop check.")
    if "incomplete" in states or "not_run" in states:
        return _finish(report, "incomplete", "ADAPT could not finish every desktop check.")
    if "check_by_eye" in states:
        return _finish(report, "check_by_eye", "Check the pictures by eye.")
    return _finish(report, "passed", "Your app passed the desktop checks.")


@operation("Testing the app on a temporary desktop")
def desktop_test(serial: str, package: str, output: Path, *, flow: Path | None = None, sizes: str = DEFAULT_SIZES,
                 yes: bool = False) -> dict[str, Any]:
    """Preview without a phone, or run the test and save its report next to the pictures."""
    report: dict[str, Any] = {"schema_version": 1, "mutations": [], "cleanup": {"status": "not_needed"},
                              "sizes": [], "resize": None, "overview": None}
    created = False
    failure_id = None
    try:
        report, steps = _checked(serial, package, output, flow, sizes)
        if not yes:
            warning = "The flow's steps really happen in the app at each size. " if steps else ""
            summary = ("ADAPT will close and reopen your app at each size. Unsaved work in it will be lost. " + warning
                       + "The phone was not contacted. Add --yes to run the test.")
            return {**report, "status": "preview", "exit_code": 0, "device_access": False,
                    "steps": [step["tool"] for step in steps], "summary": summary}
        session = dev.Session(serial)
        phone = Phone(session.adb, serial, dev_options._read_identity(session.adb, serial))
        seconds = (flow_matrix.RUN_SECONDS + 60) * (len(report["requested_sizes"]) + 1)
        with trial_run.reserve(phone.identity, client="adapt desktop test", seconds=seconds):
            shell = _shell(session)
            argv, component, previous = _prepare(phone, shell, package)
            output.mkdir(parents=True)
            created = True
            report = _run(phone, shell, report, steps, argv, component, previous)
    except KeyboardInterrupt:
        report = _finish(report, "cancelled", "You stopped the desktop test.")
    except ERRORS as exc:
        failure_id = classify(exc, area="desktop")
        reason = clean_device_text(exc, 500)
        report = _finish(report, "incomplete" if report["mutations"] else "refused", reason)
        report["error"] = reason
    if failure_id is None:
        failure_id = {"failed": "desktop.test_failed", "incomplete": "desktop.test_incomplete"}.get(report["status"])
    if failure_id:
        report = attach_failure(report, failure_id, FailureContext.from_runtime(command="desktop test"))
    if created:
        try:
            with (output / "report.json").open("x", encoding="utf-8") as stream:
                json.dump(report, stream, indent=2)
        except OSError:
            message = "ADAPT could not save report.json. Check the space and permissions in your output folder."
            report = _finish(report, "cancelled" if report["status"] == "cancelled" else "incomplete", message)
    return report


def _render(report: dict[str, Any]) -> str:
    if report["status"] == "preview":
        lines = [f"Preview for {report['package']} at {', '.join(report['requested_sizes'])}."]
        if report["steps"]:
            lines.append("Flow steps: " + ", ".join(report["steps"]))
        return "\n".join([*lines, report["summary"]])
    lines = []
    for row in report["sizes"]:
        measured = f" ({windows.describe(tuple(row['bounds']))})" if row["bounds"] else ""
        lines.append(f"{row['size']}{measured}: {row['status'].replace('_', ' ')}. {row['reason'] or ''}".rstrip())
    if resize := report["resize"]:
        lines.append(f"Resize: {resize['status'].replace('_', ' ')}. {resize['reason']}")
    if any(row["picture"] for row in report["sizes"]):
        lines.append(f"Pictures: {clean_device_text(report['output'], 500)}")
    if report["status"] not in {"passed", "check_by_eye", "failed"}:
        lines.append(report["summary"])
    return "\n".join([*lines, *report["cleanup"].get("problems", [])])


_OUTPUT = typer.Option(..., "--output", help="New folder on your computer for the pictures and report.")
_FLOW = typer.Option(None, "--flow", help="Run this flow inside the app at each size.")


@desktop.desktop_app.command("test")
def desktop_test_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from adapt devices."),
    package: str = typer.Option(..., "--package", help="Your app's exact Android application ID."),
    output: Path = _OUTPUT,
    flow: Path | None = _FLOW,
    sizes: str = typer.Option(DEFAULT_SIZES, "--sizes", help="Choose left, right, center or full, separated by commas."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Run on the phone. Without it, only preview."),
) -> None:
    """Test your app at several window sizes and check that it keeps its place when resized."""
    report = desktop_test(serial, package, output, flow=flow, sizes=sizes, yes=yes)
    typer.echo(json.dumps(report, indent=2) if json_output else _render(report))
    if not json_output and report["status"] == "refused" and "failure" in report:
        emit_failure(report["failure"]["id"], FailureContext.from_runtime(command="desktop test"))
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
