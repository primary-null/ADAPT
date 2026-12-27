"""`adapt flow matrix`: run one flow under several values of one display setting.

The order, the snapshot and the restore are `trial_run.run_values`. This module knows the settings
and their values, runs the flow, and reads the screen where each run ended.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer

from adapt_adb import (
    cli_flow,
    dev_options,
    dev_profiles,
    rapid,
    screen_lock,
    trial_run,
)
from adapt_adb.app_evidence import _guard_and_run, clean_device_text
from adapt_adb.cli_flow import flow_app
from adapt_adb.dev_entries import plain_number
from adapt_adb.development import validate_package
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.flow import _scrub_secrets, typed_secrets
from adapt_adb.progress import operation
from adapt_adb.render.ui_summary import UiDumpError, _xml_geometry, capture_ui_summary
from adapt_adb.trial_run import Axis, Phone, TrialError, Value

MAX_VALUES = 6
MAX_NAMES = 5
RUN_SECONDS = 180  # one run with its checks; the flow's own limit is 120
BARS = r"statusBars|navigationBars|displayCutout|ITYPE_STATUS_BAR|ITYPE_NAVIGATION_BAR"
NOTE = ("Each value was run once, so a different result can also be chance or something left over from an earlier run. "
        "Only the screen where each run ended was read. Not checked: cut-off text, controls that Android leaves out because "
        "they are off the screen, controls in scrolling lists or under the keyboard, and colours.")
FIXED_POINTS = " This flow taps or swipes at fixed points, which can miss when the layout moves."

Box = tuple[int, int, int, int]


@dataclass(frozen=True)
class AxisRange:
    """The values a person may ask for, and the ones used when they name none."""

    axis: Axis
    defaults: tuple[str, ...]
    hint: str
    low: float | None = None  # None: `defaults` are the only values
    high: float | None = None


AXES: dict[str, AxisRange] = {item.axis.name: item for item in (
    AxisRange(Axis("font-size", "trial-font-size", "the font size"), ("0.85", "1.0", "1.3", "2.0"), "0.85 to 2.0", 0.85, 2.0),
    AxisRange(Axis("animator", "trial-animator", "the animator duration scale"), ("0", "1", "2"), "0 to 10", 0, 10),
    AxisRange(Axis("dark-mode", "trial-dark-mode", "the dark theme"), ("no", "yes"), "yes or no"),
    AxisRange(Axis("width", "trial-width", "the usable width in dp"), ("360", "411", "600"), "whole numbers from 320 to 840", 320, 840),
)}


# -- values -----------------------------------------------------------------


def parse_values(chosen: AxisRange, text: str | None) -> list[str]:
    """The values to try, checked without the phone. Repeats are dropped."""
    if text is None:
        return list(chosen.defaults)
    name = chosen.axis.name
    found: dict[Any, str] = {}
    for part in (item.strip() for item in text.split(",")):
        number = plain_number(part) if re.fullmatch(r"[0-9]{3}" if name == "width" else r"[0-9]{1,2}(\.[0-9]{1,3})?", part) else None
        allowed = part in chosen.defaults if chosen.low is None else number is not None and chosen.low <= float(number) <= chosen.high
        if not allowed:
            raise TrialError(f"{clean_device_text(part, 40) or 'An empty value'} is not a value for {name}. "
                             f"Use {chosen.hint}, with commas between several.")
        found.setdefault(part if number is None else number, part)
    if len(found) > MAX_VALUES:
        raise TrialError(f"Give at most {MAX_VALUES} values.")
    return list(found.values())


def screen_size(text: str) -> tuple[int, int] | None:
    """Width and height in pixels from `wm size`. An override is what the phone uses."""
    found = dict(re.findall(r"(?m)^(Physical|Override) size: ([0-9]{2,5}x[0-9]{2,5})\s*$", text))
    size = found.get("Override") or found.get("Physical")
    if size is None:
        return None
    width, height = size.split("x")
    return int(width), int(height)


def _density(state: str, physical: int) -> int:
    return physical if state == "default" else int(state.split(":")[1])


def density_for(width_dp: int, pixels: int, physical: int) -> str:
    """The density state that makes the screen `width_dp` wide. Rounded so that it is never narrower than asked."""
    density = pixels * 160 // width_dp
    # Android drops an override that equals the phone's own density.
    state = "default" if density == physical else f"override:{density}"
    if not dev_profiles.TRIAL_PROFILE_BY_NAME["trial-width"].steps[0].trial.accepts(state):
        raise TrialError(f"A width of {width_dp} dp needs a display density of {density} on this phone, which ADAPT does not set.")
    return state


def plan_values(axis: Axis, texts: Sequence[str], original: dict[str, Any], pixels: int | None) -> list[Value]:
    """What to write for each value, and which of them the phone already has."""
    if axis.name == "width":
        states = [density_for(int(text), pixels, original["extras"]["physical"]) for text in texts]
        return [Value(text, state, state == original["value"]) for text, state in zip(texts, states)]
    if axis.name == "dark-mode":
        return [Value(text, text, text == original["value"]) for text in texts]
    now = plain_number(original["value"] if original["present"] else "1")  # Android uses 1 when the setting is absent
    return [Value(text, text, plain_number(text) == now) for text in texts]


def describe_original(axis: Axis, original: dict[str, Any], pixels: int | None) -> str:
    if axis.name == "width":
        density = _density(original["value"], original["extras"]["physical"])
        return f"{pixels * 160 // density} ({'no density override' if original['value'] == 'default' else f'density {density}'})"
    return original["value"] if original["present"] else "not set"


# -- the screen where a run ended -------------------------------------------


def _box(text: str | None) -> Box | None:
    match = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", text or "")
    return (int(match[1]), int(match[2]), int(match[3]), int(match[4])) if match else None


def _overlap(a: Box, b: Box) -> bool:
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def read_bars(text: str) -> tuple[list[Box] | None, float | None]:
    """Where the system bars and the cutout are, and the screen's width in dp, from `dumpsys window displays`.

    None means that the phone did not say.
    """
    part = re.search(r"(?ms)^ *Display: mDisplayId=0\b(.*?)(?=^ *Display: mDisplayId=|\Z)", text)
    section = part[1] if part else ""
    frames = re.findall(rf"InsetsSource\b.*?\btype=(?:{BARS}) frame=(\[-?\d+,-?\d+\]\[-?\d+,-?\d+\]) visible=(true|false)", section)
    size = re.search(r"\binit=\d+x\d+ (\d+)dpi(?:.*? base=\d+x\d+ (\d+)dpi)?.*? cur=(\d+)x\d+", section)
    boxes = {_box(frame) for frame, visible in frames if visible == "true"}
    return sorted(boxes) if frames else None, round(int(size[3]) * 160 / int(size[2] or size[1]), 1) if size else None


def _is_field(node: ET.Element) -> bool:
    kind = node.get("class", "")
    return "EditText" in kind or "AutoCompleteTextView" in kind or node.get("password") == "true"


def _name(node: ET.Element) -> str:
    """What the control is called on the screen. What stands in a text field is private and never used."""
    for item in node.iter("node"):
        text = (item.get("text") or item.get("content-desc") or "").strip()
        if text and not _is_field(item):
            return text
    return node.get("resource-id", "").rpartition("/")[2] or node.get("class", "").rpartition(".")[2] or "no name"


def _named(nodes: list[ET.Element], secrets: Sequence[str]) -> dict[str, Any]:
    return {"count": len(nodes), "names": [clean_device_text(_scrub_secrets(_name(node), secrets), 60) for node in nodes[:MAX_NAMES]]}


def check_controls(xml_text: str, package: str, bars: list[Box] | None, secrets: Sequence[str] = ()) -> dict[str, Any]:
    """The app's controls that reach outside the window's safe area, and clickable ones without a size."""
    root = ET.fromstring(xml_text[xml_text.index("<hierarchy"):xml_text.rindex("</hierarchy>") + len("</hierarchy>")])
    window = _xml_geometry(root)["window"]
    if window is None or not any(node.get("package") == package for node in root.iter("node")):
        return {"status": "unknown", "reason": "Your app was not on the screen where the run ended."}
    half = (window[2] - window[0]) * (window[3] - window[1]) / 2
    outside: list[ET.Element] = []
    no_size: list[ET.Element] = []

    def visit(node: ET.Element, skip: bool) -> None:
        box = _box(node.get("bounds"))
        if node.get("package") == package and box and node.get("visible-to-user") != "false":
            width, height = box[2] - box[0], box[3] - box[1]
            control = _is_field(node) or any(node.get(key) == "true" for key in ("clickable", "long-clickable", "checkable"))
            if width <= 0 or height <= 0:
                if node.get("clickable") == "true":
                    no_size.append(node)
            elif control and not skip and width * height < half:  # a clickable background may fill the window
                past_edge = box[0] < window[0] or box[1] < window[1] or box[2] > window[2] or box[3] > window[3]
                if past_edge or any(_overlap(box, bar) for bar in bars or ()):
                    outside.append(node)
                    skip = True  # count a control once, not its parts too
        skip = skip or node.get("scrollable") == "true"  # a list can move its controls into view
        for child in node.findall("node"):
            visit(child, skip)

    for top in root.findall("node"):
        visit(top, False)
    return {"status": "observed", "reason": "The phone did not say where its system bars are." if bars is None else None,
            "outside_safe_area": None if bars is None else _named(outside, secrets), "no_size": _named(no_size, secrets)}


def read_screen(adb: Path, serial: str, package: str, secrets: Sequence[str]) -> dict[str, Any]:
    """The screen where a run ended. One that cannot be read is `unknown`, and never changes the run's own result."""
    dumps: list[str] = []
    width = None
    try:
        guarded = cli_flow._mcp_tools().guarded_runner(adb)

        def keep(argv: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
            result = guarded(argv, **options)
            dumps.append(result.stdout or "")
            return result

        found = _guard_and_run(adb, serial, ["shell", "dumpsys", "window", "displays"],
                               runner=subprocess.run, timeout=15, preflight_checked=[True])
        bars, width = read_bars(found["stdout"].replace("\r\n", "\n") if found["status"] == "observed" else "")
        # ADAPT's own reader leaves out controls without a size and does not say what scrolls, so use Android's.
        capture_ui_summary(adb, serial, runner=keep, allow_device_file=False, backend="uiautomator")
        screen = check_controls(dumps[-1], package, bars, secrets)
    except UiDumpError as exc:
        screen = {"status": "unknown", "reason": "The screen kept changing, so it could not be read."
                  if exc.reason in {"idle_timeout", "timeout"} else "The screen could not be read."}
    except Exception:  # noqa: BLE001 - the flow has already finished, and its result stands
        screen = {"status": "unknown", "reason": "The screen could not be read."}
    return {**screen, "screen_width_dp": width}


# -- the command ------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    chosen: AxisRange
    values: list[str]
    flow: str
    steps: list[dict[str, Any]]
    snapshot: Path
    note: str


def _checked(serial: str, package: str, file: Path, axis: str, values: str | None, snapshot: Path) -> _Plan:
    """Everything that can be checked without the phone."""
    validate_target(serial)
    validate_package(package)
    chosen = AXES.get(axis)
    if chosen is None:
        raise TrialError("Unknown axis. Choose one of: " + ", ".join(AXES) + ".")
    texts = parse_values(chosen, values)
    name, steps = rapid._load_journey(file, package, serial)
    snapshot = Path(os.path.abspath(snapshot))
    trial_run.check_snapshot_path(snapshot)
    fixed = any(step["tool"] in {"tap", "swipe"} for step in steps)
    return _Plan(chosen, texts, name, steps, snapshot, NOTE + (FIXED_POINTS if fixed else ""))


def matrix_preview(serial: str, package: str, file: Path, axis: str, values: str | None, snapshot: Path) -> dict[str, Any]:
    """What `--yes` would do. Never contacts the phone."""
    plan = _checked(serial, package, file, axis, values, snapshot)
    return {"schema_version": 1, "status": "preview", "exit_code": 0, "serial": serial, "package": package, "flow": plan.flow,
            "axis": axis, "axis_label": plan.chosen.axis.label, "values": plan.values, "snapshot": str(plan.snapshot),
            "device_access": False, "steps": [step.get("label") or step["tool"] for step in plan.steps],
            "note": "Nothing was run and the phone was not contacted. Add --yes to run it."}


def _pixels(phone: Phone) -> int:
    """The shorter side of the screen: its width when the phone is upright."""
    size = screen_size(dev_options._run_checked(phone.adb, phone.serial, ["shell", "wm", "size"]))
    if size is None:
        raise tagged(TrialError("The phone's screen size could not be read. Nothing was changed."), "app.matrix_blocked")
    return min(size)


def _still_same(phone: Phone, package: str, app: tuple[int, int], boots: int | None, pixels: int | None) -> Callable[[], str | None]:
    def check() -> str | None:
        try:
            if dev_options._read_identity(phone.adb, phone.serial) != phone.identity:
                return "The phone, its Android build or its current user changed during the test."
            if rapid._read_app(phone.serial, package, phone.identity.android_user) != app:
                return "Your app was updated or reinstalled during the test."
            now = rapid._boot_count(phone.adb, phone.serial)
            if pixels is not None and _pixels(phone) != pixels:
                return "The phone's screen changed size during the test."
        except (dev_options.DevOptionsError, UnsafeAdbServerError, ValueError):
            return "The phone or your app could not be checked again."
        if boots is None or now is None:
            return "ADAPT could not check whether the phone restarted."
        return None if now == boots else "The phone restarted during the test."
    return check


@operation("Running the flow at each value")
def matrix_run(serial: str, package: str, file: Path, axis: str, values: str | None, snapshot: Path) -> dict[str, Any]:
    """Run a flow at the phone's own value and at each other value of one setting, then put it back.

    Raises before any change when the phone, app, flow, values or snapshot path is not usable.
    """
    plan = _checked(serial, package, file, axis, values, snapshot)
    setting = plan.chosen.axis
    adb = dev_options._resolve_adb_path(None)
    phone = Phone(adb, serial, dev_options._read_identity(adb, serial))
    with trial_run.reserve(phone.identity, client="adapt flow matrix", seconds=RUN_SECONDS * (len(plan.values) + 1)):
        pending = trial_run.pending_changes(phone.identity, plan.snapshot.parent)
        if pending:
            raise tagged(TrialError("An earlier ADAPT change on this phone was not put back. Restore it first: "
                                    + trial_run.recovery_command(serial, pending[0])), "devopts.snapshot_pending")
        app = rapid._read_app(serial, package, phone.identity.android_user)
        boots = rapid._boot_count(adb, serial)
        original = setting.read(phone)
        pixels = _pixels(phone) if axis == "width" else None
        planned = plan_values(setting, plan.values, original, pixels)
        secrets = typed_secrets(plan.steps)

        def run(value: Value | None) -> dict[str, Any]:
            outcome = rapid._run_once(adb, serial, package, plan.steps)
            screen = outcome["screen"] = read_screen(adb, serial, package, secrets)
            if value is not None and pixels is not None:
                measured, planned_dp = screen["screen_width_dp"], pixels * 160 / _density(value.written, original["extras"]["physical"])
                if measured is None:
                    outcome["gap"] = f"ADAPT could not read how wide the screen was at width {value.text}."
                elif abs(measured - planned_dp) > 1:
                    outcome["gap"] = f"At width {value.text} the screen was {measured:g} dp wide where the run ended."
            return outcome

        report = trial_run.run_values(setting, phone, plan.snapshot, original, planned, run,
                                      _still_same(phone, package, app, boots, pixels))
    report["failure_id"] = _own_id(report["failure_id"])
    return {"schema_version": 1, **report, "original_label": describe_original(setting, original, pixels), "axis_label": setting.label,
            "serial": serial, "package": package, "version_code": app[1], "android_user": phone.identity.android_user, "flow": plan.flow,
            "snapshot": str(plan.snapshot) if plan.snapshot.exists() else None, "note": plan.note}


def _own_id(failure_id: str | None) -> str | None:
    """The runner names its failures for `rapid run`; this command has guidance of its own."""
    return failure_id and failure_id.replace("app.trial_", "app.matrix_")


def _controls(found: dict[str, Any] | None, what: str) -> str:
    if not found or not found["count"]:
        return ""
    names = ", ".join(found["names"]) + (", ..." if found["count"] > len(found["names"]) else "")
    return f", {found['count']} control{'' if found['count'] == 1 else 's'} {what} ({names})"


def _describe(row: dict[str, Any]) -> str:
    if row["status"] == "skipped":
        return "same as the original, not run again"
    text = row["status"].replace("_", " ")
    if row["status"] in {"not_run", "not_finished"}:
        return text
    step, crash = row.get("failed_step"), (row.get("crash") or {}).get("kind")
    if step:
        text += f" at step {step['step']} ({step['label'] or step['tool']})"
        if row.get("phone_state"):
            text += f", {screen_lock.SHORT[row['phone_state']]}"
        if crash in {"java_crash", "native_crash", "anr"}:
            text += ", your app crashed or froze"
    elif row["status"] != "passed" and row.get("reason"):
        text += f" ({row['reason'].rstrip('.')})"
    screen = row.get("screen") or {}
    if screen.get("status") == "unknown":
        return text + ", controls not checked"
    return (text + _controls(screen.get("outside_safe_area"), "outside the safe area")
            + _controls(screen.get("no_size"), "without a size"))


def _render_preview(report: dict[str, Any]) -> str:
    return "\n".join([
        "ADAPT / FLOW MATRIX / PREVIEW", f"App: {report['package']}", f"Flow: {report['flow']}",
        f"1. Run the flow at your own value of {report['axis_label']}: " + ", ".join(report["steps"]),
        f"2. Save your own value to {report['snapshot']}",
        f"3. Run the flow at {report['axis']} " + ", ".join(report["values"]) + ". A value equal to your own is skipped.",
        "4. Put your own value back", report["note"]])


def _render_run(report: dict[str, Any]) -> str:
    original, restore = report["original_label"], report["restore"]
    lines = ["ADAPT / FLOW MATRIX", f"App: {report['package']}, version code {report['version_code']}", f"Flow: {report['flow']}"]
    if report["baseline"] is not None:
        lines.append(f"original {original}: {_describe(report['baseline'])}")
    lines += [f"{report['axis']} {row['value']}: {_describe(row)}" for row in report["values"]]
    if restore["status"] == "restored":
        lines.append(f"original {original} restored")
    elif restore["status"] != "not_needed":
        lines.append(f"original {original} not restored. {restore['reason']}")
    lines += [f"  {item}" for item in restore.get("conflicts", [])]
    lines += [f"Gap: {item}" for item in report["gaps"]]
    lines.append(f"Result: {report['status'].replace('_', ' ')}. {report['reason']}")
    if restore.get("recovery_command"):
        lines.append("To put the phone back, run: " + restore["recovery_command"])
    if report["baseline"] is not None:
        lines.append(report["note"])
    return "\n".join(lines)


@flow_app.command("matrix")
def matrix_command(
    file: Path = typer.Argument(..., help="The `.flow.json` file to run once for each value."),
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your app's exact application ID. The flow must name the same one."),
    axis: str = typer.Option(..., "--axis", help="The one setting to change: " + ", ".join(AXES) + "."),
    snapshot: Path = typer.Option(..., "--snapshot", help="New file that keeps the original value for recovery."),
    values: str | None = typer.Option(None, "--values", help="Values to try, separated by commas. Without it, a short fixed list."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Run it on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Run a flow at several values of one display setting, then put the setting back."""
    try:
        report = (matrix_run if yes else matrix_preview)(serial, package, file, axis, values, snapshot)
        failure_id = report.pop("failure_id", None)
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        failure_id = _own_id(classify(exc, area="dev_options"))
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), 2000)}
    context = FailureContext.from_runtime(command="flow matrix")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        if report["status"] == "refused":
            typer.echo(f"Error: {report['error']}", err=True)
        else:
            typer.echo(_render_run(report) if yes else _render_preview(report))
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
