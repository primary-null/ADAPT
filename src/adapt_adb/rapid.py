"""The Rapid ADAPT testing option within the ADAPT application."""
from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping

import typer

from adapt_adb import dev_options, screen_lock, trial_run
from adapt_adb import development as dev
from adapt_adb.app_evidence import _guard_and_run, clean_device_text, crash_report
from adapt_adb.cli_flow import call_step_tool
from adapt_adb.development import _emit, validate_package
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import FailureContext, attach_failure, classify, emit_failure, tagged
from adapt_adb.flow import MAX_TIMEOUT_S, bind_flow, load_flow_file, resolve_flow_package, run_steps
from adapt_adb.progress import operation
from adapt_adb.trial_run import FACTORS, TrialError

rapid_app = typer.Typer(help="Rapid ADAPT option within ADAPT: check, prepare, reproduce, capture and restore. Start with a plan, or compare a flow with and without one setting.", no_args_is_help=True)

RUN_NOTE = ("One run of each shows only whether the results differed. It does not show why: the setting, chance or "
            "something left over from the first run can all explain a difference.")


def plan(serial: str, *, package: str | None = None, session_dir: Path = Path("rapid-session"), fast_ui: bool = False) -> dict[str, Any]:
    validate_target(serial)
    if package is not None:
        validate_package(package)
    awake = str(session_dir / "stay-awake.json")
    animations = str(session_dir / "fast-ui.json")
    steps = [
        {"stage": "check", "purpose": "Observe Android capabilities and original testing settings", "commands": [
            ["adapt", "android", "capabilities", "-s", serial, "--json"],
            ["adapt", "dev-options", "inspect", "-s", serial, "--json"]]},
    ]
    if package is not None:
        steps[0]["commands"].append(["adapt", "app", "validate", "-s", serial, "--package", package, "--json"])
    steps.append({"stage": "prepare", "purpose": "Keep the screen on while USB-powered; preserve existing charging modes", "commands": [
        ["adapt", "dev-options", "apply", "--profile", "stay-awake", "-s", serial, "--snapshot", awake]]})
    if fast_ui:
        steps[-1]["commands"].append(["adapt", "dev-options", "apply", "--profile", "fast-ui", "-s", serial, "--snapshot", animations])
    steps.append({"stage": "reproduce", "purpose": "Run one deliberate app journey and record UI/timing evidence", "commands": []})
    capture = (["adapt", "logs", "capture", "-s", serial, "--package", package, "--lines", "200", "--output", str(session_dir / "app-logs.json")]
               if package else ["adapt", "logs", "diagnostic", "-s", serial, "--topic", "window", "--minutes", "2", "--output", str(session_dir / "window-logs.json")])
    steps.append({"stage": "capture", "purpose": "Collect focused existing logs; empty output is not a passing test", "commands": [capture]})
    recovery = []
    if fast_ui:
        recovery.append(["adapt", "dev-options", "restore", "-s", serial, "--snapshot", animations])
    recovery.append(["adapt", "dev-options", "restore", "-s", serial, "--snapshot", awake])
    steps.append({"stage": "restore", "purpose": "Restore only profiles actually applied; retain snapshots and resolve conflicts", "commands": recovery})
    return {"schema_version": 1, "application": "ADAPT", "command_group": "rapid", "label": "Rapid ADAPT", "status": "plan_only", "serial": serial, "package": package,
            "device_access": False, "commands_executed": [], "files_created": [], "steps": steps,
            "deeper_diagnostics": "adapt logs guide --topic all",
            "notes": ["Execute each selected command deliberately; this plan runs none and is not an automatic session supervisor",
                      "Choose new snapshot paths. Apply refuses overwriting existing snapshots; restore is explicit and best-effort",
                      "Stay-awake needs USB power; it neither unlocks the phone nor overrides device policy",
                      "Fast UI is opt-in and can hide animation-dependent bugs; omit it for animation/performance acceptance",
                      "Samsung/vendor verbose logging, full bug reports, debugger selection, desktop mode and installations are outside the rapid path",
                      "Logs and recovery snapshots may contain private data; review before sharing"]}


@rapid_app.command("plan")
def plan_command(serial: str = typer.Option(..., "--serial", "-s"), package: str | None = typer.Option(None, "--package"), session_dir: Path = typer.Option(Path("rapid-session"), "--session-dir"), fast_ui: bool = typer.Option(False, "--fast-ui"), json_output: bool = typer.Option(False, "--json")):
    """Preview the rapid test loop, with exact target and explicit recovery commands."""
    if json_output:
        _emit(plan, True, serial=serial, package=package, session_dir=session_dir, fast_ui=fast_ui)
        return
    try:
        report = plan(serial, package=package, session_dir=session_dir, fast_ui=fast_ui)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        emit_failure(classify(exc), FailureContext.from_runtime(command="rapid plan"))
        raise typer.Exit(2) from exc
    typer.echo("ADAPT / RAPID ADAPT OPTION / TEST LOOP / PLAN ONLY")
    for step in report["steps"]:
        typer.echo(f"\n{step['stage'].upper()} / {step['purpose']}")
        for argv in step["commands"]:
            command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv) if os.name == "nt" else shlex.join(argv)
            typer.echo("  " + command)
    for note in report["notes"]:
        typer.echo("\n" + note)
    typer.echo("\nDeeper diagnostics: " + report["deeper_diagnostics"])


def _load_journey(path: Path, package: str, serial: str) -> tuple[str, list[dict[str, Any]]]:
    """The flow's name and steps, read once so both runs do exactly the same."""
    flow = load_flow_file(path)
    if flow.variables:
        raise TrialError(f"This flow needs values for: {', '.join(flow.variables)}. A trial passes none, so use a flow without variables.")
    if resolve_flow_package(flow) != package:
        raise TrialError(f'The flow must name the app you selected. Add "package": "{package}" to the flow file.')
    return flow.name, bind_flow(flow, device=serial)


def _read_app(serial: str, package: str, user: int) -> tuple[int, int]:
    """The installed app's UID and version code for the bound user, both proven."""
    app = dev.validate_app(serial, package)
    if app["status"] != "passed":
        text = ("The app is not installed for the current user." if app["status"] == "failed"
                else "The phone did not say whether the app is installed.")
        raise tagged(TrialError(text), dev.report_failure_id(app) or "app.validation_inconclusive")
    uid, version = app["package_uid"], app["metadata"]["version_code"]
    if uid is None or version is None or app["android_user"] != user:
        raise tagged(TrialError("The app's exact version or user could not be read."), "app.validation_inconclusive")
    return uid, version


def _boot_count(adb: Path, serial: str) -> int | None:
    result = _guard_and_run(adb, serial, ["shell", "settings", "get", "global", "boot_count"],
                            runner=subprocess.run, timeout=10, preflight_checked=[True])
    text = result["stdout"].strip() if result["status"] == "observed" else ""
    return int(text) if re.fullmatch(r"[0-9]{1,9}", text) else None


def _new_crash(adb: Path, serial: str, package: str, mark: str | None) -> dict[str, Any]:
    """The app's crash or freeze since `mark`. Without a mark an old crash could count, so it is unknown."""
    if mark is None:
        return {"kind": "unknown", "reason": "The phone's clock could not be read."}
    try:
        found = crash_report(adb, serial, package, since=mark)
    except (ValueError, UnsafeAdbServerError):
        return {"kind": "unknown", "reason": "The crash records could not be read."}
    return {key: found[key] for key in ("kind", "time", "exception_class")}


def _run_once(adb: Path, serial: str, package: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    mark = call_step_tool("log_mark", {"device": serial}).get("mark")
    result = screen_lock.explain(run_steps(steps, call_step_tool, device=serial, timeout_s=MAX_TIMEOUT_S), adb, serial)
    crash = _new_crash(adb, serial, package, mark)
    outcome = {key: result[key] for key in ("status", "steps_run", "steps_total", "duration_ms")}
    outcome["reason"] = clean_device_text(result["reason"], 300) or None
    failed = result["failed_step"]
    outcome["failed_step"] = None if failed is None else {
        "step": failed["index"] + 1, "tool": failed["tool"], "label": failed["label"], "error": failed["error"].get("error")}
    if "phone_state" in result:
        outcome["phone_state"] = result["phone_state"]
    outcome["crash"] = crash
    if result["status"] == "passed" and crash["kind"] not in {"none_found", "unknown"}:
        outcome.update(status="crashed", reason=f"Every step passed, but your app crashed or froze ({crash['kind']}).")
    return outcome


def _checked(serial: str, package: str, flow: Path, trial: str, snapshot: Path,
             factors: Mapping[str, trial_run.Factor] = FACTORS) -> tuple[trial_run.Factor, str, list[dict[str, Any]], Path]:
    """Everything that can be checked without the phone."""
    validate_target(serial)
    validate_package(package)
    factor = factors.get(trial)
    if factor is None:
        raise TrialError("Unknown trial. Choose one of: " + ", ".join(factors) + ".")
    name, steps = _load_journey(flow, package, serial)
    snapshot = Path(os.path.abspath(snapshot))
    trial_run.check_snapshot_path(snapshot)
    return factor, name, steps, snapshot


def rapid_preview(serial: str, package: str, flow: Path, trial: str, snapshot: Path) -> dict[str, Any]:
    """What `rapid run --yes` would do. Never contacts the phone."""
    factor, name, steps, snapshot = _checked(serial, package, flow, trial, snapshot)
    return {"schema_version": 1, "status": "preview", "exit_code": 0, "serial": serial, "package": package, "flow": name,
            "trial_name": factor.name, "trial_label": factor.label, "snapshot": str(snapshot), "device_access": False,
            "steps": [step.get("label") or step["tool"] for step in steps],
            "note": "Nothing was run and the phone was not contacted. Add --yes to run it."}


@operation("Running the flow with and without the setting")
def rapid_run(serial: str, package: str, flow: Path, trial: str, snapshot: Path) -> dict[str, Any]:
    """Run a flow, change one setting, run it again and put the setting back.

    Raises before any change when the phone, app, flow or snapshot path is not usable.
    """
    factor, name, steps, snapshot = _checked(serial, package, flow, trial, snapshot)
    return run_factor(factor, name, snapshot, serial, package, lambda phone: _run_once(phone.adb, serial, package, steps))


def run_factor(
    factor: trial_run.Factor, name: str, snapshot: Path, serial: str, package: str,
    once: Callable[[trial_run.Phone], dict[str, Any]],
    afterwards: Callable[[trial_run.Phone, dict[str, Any]], None] = lambda phone, report: None,
) -> dict[str, Any]:
    """Bind the phone and app, then run the trial. `afterwards` runs last, while the phone is still reserved."""
    adb = dev_options._resolve_adb_path(None)
    identity = dev_options._read_identity(adb, serial)
    with trial_run.reserve(identity):
        pending = trial_run.pending_changes(identity, snapshot.parent)
        if pending:
            raise tagged(TrialError("An earlier ADAPT change on this phone was not put back. Restore it first: "
                                    + trial_run.recovery_command(serial, pending[0])), "devopts.snapshot_pending")
        app = _read_app(serial, package, identity.android_user)
        boots = _boot_count(adb, serial)

        def still_same() -> str | None:
            try:
                if dev_options._read_identity(adb, serial) != identity:
                    return "The phone, its Android build or its current user changed during the test."
                if _read_app(serial, package, identity.android_user) != app:
                    return "Your app was updated or reinstalled during the test."
                now = _boot_count(adb, serial)
            except (dev_options.DevOptionsError, UnsafeAdbServerError, ValueError):
                return "The phone or your app could not be checked again."
            if boots is None or now is None:
                return "ADAPT could not check whether the phone restarted."
            return None if now == boots else "The phone restarted during the test."

        phone = trial_run.Phone(adb, serial, identity)
        report = trial_run.run_trial(factor, phone, snapshot, lambda: once(phone), still_same)
        afterwards(phone, report)
    return {"schema_version": 1, **report, "trial_label": factor.label, "serial": serial, "package": package,
            "version_code": app[1], "android_user": identity.android_user, "flow": name,
            "snapshot": str(snapshot) if snapshot.exists() else None, "note": RUN_NOTE}


def _describe_run(outcome: dict[str, Any] | None, status: str) -> str:
    if outcome is None:
        return "not finished" if status == "cancelled" else "not run"
    text = outcome["status"].replace("_", " ")
    step = outcome.get("failed_step")
    if step:
        text += f" at step {step['step']} of {outcome['steps_total']} ({step['label'] or step['tool']})"
    elif outcome.get("steps_total"):
        text += f", {outcome['steps_run']} of {outcome['steps_total']} steps"
    if outcome.get("duration_ms") is not None:
        text += f", {outcome['duration_ms'] / 1000:.1f} s"
    return text + (f". {outcome['reason']}" if outcome.get("reason") else "")


def _render_preview(report: dict[str, Any]) -> str:
    return "\n".join([
        "ADAPT / RAPID RUN / PREVIEW", f"App: {report['package']}", f"Flow: {report['flow']}",
        "1. Run the flow: " + ", ".join(report["steps"]),
        f"2. Save the original setting to {report['snapshot']}",
        f"3. Run the flow again with {report['trial_label']}",
        "4. Put the original setting back", report["note"]])


def _render_run(report: dict[str, Any]) -> str:
    settings, restore = report["settings"], report["restore"]
    originals = ", ".join(f"{item['name']} = {item['original'] if item['original_was_set'] else 'not set'}" for item in settings)
    lines = ["ADAPT / RAPID RUN", f"App: {report['package']}, version code {report['version_code']}",
             f"Flow: {report['flow']}", f"Original: {originals}"]
    if report["status"] != "unchanged":
        lines += [f"First run: {_describe_run(report['baseline'], report['status'])}",
                  f"Second run, {report['trial_label']}: {_describe_run(report['trial'], report['status'])}"]
    if report["trial"] is not None:
        found = [f"time {item['baseline'] / 1000:.1f} s -> {item['trial'] / 1000:.1f} s" if item["what"] == "duration_ms" else
                 f"{item['what']} {item['baseline']} -> {item['trial']}" + (f" at step {item['step']}" if item.get("step") else "")
                 for item in report["differences"]]
        lines.append("Different: " + ("; ".join(found) or "nothing found"))
    if restore["status"] == "restored":
        count = sum(item["differs"] for item in settings)
        lines.append(f"Restore: {count} of {count} back to the original")
    else:
        lines.append(f"Restore: {restore['status'].replace('_', ' ')}. {restore['reason']}")
    lines += [f"  {item}" for item in restore.get("conflicts", [])]
    lines += [f"Gap: {item}" for item in report["gaps"]]
    lines.append(f"Result: {report['status'].replace('_', ' ')}. {report['reason']}")
    if restore.get("recovery_command"):
        lines.append("To put the phone back, run: " + restore["recovery_command"])
    if report["trial"] is not None:
        lines.append(report["note"])
    return "\n".join(lines)


@rapid_app.command("run")
def run_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your app's exact application ID. The flow must name the same one."),
    flow: Path = typer.Option(..., "--flow", help="The flow file to run twice."),
    trial: str = typer.Option(..., "--trial", help="The one thing to change: " + " or ".join(FACTORS) + "."),
    snapshot: Path = typer.Option(..., "--snapshot", help="New file that keeps the original values for recovery."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Run it on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Run a flow, change one setting, run the flow again and put the setting back."""
    try:
        report = (rapid_run if yes else rapid_preview)(serial, package, flow, trial, snapshot)
        failure_id = report.pop("failure_id", None)
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        failure_id = classify(exc, area="dev_options")
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), 2000)}
    context = FailureContext.from_runtime(command="rapid run")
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
