"""`adapt app backup-check`: erase and restore a debug app, then check its restored data with a flow.

Android's backup test steps: https://developer.android.com/identity/data/testingbackup
AndroidX backup testing: https://developer.android.com/studio/preview/backup-restore-testing
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import typer

from adapt_adb import app_checks, dev_options, rapid, safety, trial_run
from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    query_failure_id,
    tagged,
)

LOCAL = "com.android.localtransport/.LocalTransport"
WARNING = "This test erases the app's data. It backs up and restores only this app."
CHANGE_TIMEOUT = 120
MAX_OUTPUT = 2 * 1024 * 1024
EXIT_CODES = {"preview": 0, "passed": 0, "failed": 1, "backup_refused": 1, "data_lost": 1,
              "transport_not_restored": 1, "refused": 2, "cancelled": 130}
FAILURES = {"transport_not_restored": "app.backup_transport_not_restored"}
_FLOW = typer.Option(..., "--flow", help="The flow that checks the restored app data.")


def _result(report: dict[str, Any], status: str, summary: str) -> dict[str, Any]:
    return {**report, "status": status, "exit_code": EXIT_CODES[status], "summary": summary}


def _checked(serial: str, package: str, flow: Path) -> tuple[str, list[dict[str, Any]]]:
    validate_target(serial)
    dev.validate_package(package)
    return rapid._load_journey(flow, package, serial)


def backup_check_preview(serial: str, package: str, flow: Path) -> dict[str, Any]:
    """Preview the check without contacting the phone."""
    name, _ = _checked(serial, package, flow)
    return _result({"schema_version": 1, "serial": serial, "package": package, "flow": clean_device_text(name),
                    "warning": WARNING, "mutations": [], "device_access": False}, "preview",
                   "ADAPT will run the flow, back up this debug app on the phone, erase its data, restore it, and run the flow again. "
                   "To run the check, add both --yes and --erase-app-data.")


def _app_flags(text: str, package: str) -> set[str] | None:
    """Read the installed package's own flags from its top-level block."""
    installed = re.split(r"(?m)^Hidden system packages:\s*$", text, maxsplit=1)[0]
    headers = list(re.finditer(rf"(?m)^( *)Package \[{re.escape(package)}\] \([^\r\n)]*\):[ \t]*$", installed))
    if len(headers) != 1:
        return None
    header = headers[0]
    indent = len(header[1])
    direct = re.compile(r" {" + str(indent + 2) + r"}(?:flags|pkgFlags)=\[([^\]]*)\][ \t]*")
    flags: set[frozenset[str]] = set()
    for line in installed[header.end():].splitlines():
        if line.strip() and len(line) - len(line.lstrip(" ")) <= indent:
            break
        if match := direct.fullmatch(line):
            flags.add(frozenset(match[1].split()) & {"DEBUGGABLE", "ALLOW_BACKUP"})
    return set(flags.pop()) if len(flags) == 1 else None


def _check_app(session: dev.Session, package: str) -> None:
    installation, _, status = dev.package_installation(session, package, 0)
    if installation != "installed":
        raise tagged(dev.DevelopmentError("The app must be installed for Android user 0."),
                     query_failure_id(status, "app.validation_failed"))
    apps = app_checks._read(session, ["shell", "pm", "list", "packages", "-3", "--user", "0", package],
                            "ADAPT could not check whether this is a user-installed app.")
    if f"package:{package}" not in apps.splitlines():
        raise tagged(dev.DevelopmentError("The backup check needs a user-installed app."), "app.validation_failed")
    text = app_checks._read(session, ["shell", "dumpsys", "package", package], "The app's package flags could not be read.")
    flags = _app_flags(text, package)
    if flags is None:
        raise tagged(dev.DevelopmentError("ADAPT could not confirm the app's debug and backup flags."), "app.validation_failed")
    if "DEBUGGABLE" not in flags:
        raise tagged(dev.DevelopmentError("The backup check needs a debuggable test build of your app."), "app.validation_failed")
    if "ALLOW_BACKUP" not in flags:
        raise tagged(dev.DevelopmentError("This build of the app does not allow backup."), "app.validation_failed")


def _active_transport(session: dev.Session) -> str:
    text = app_checks._read(session, ["shell", "bmgr", "list", "transports"], "The phone's backup transports could not be read.")
    active = [line.strip().removeprefix("* ") for line in text.splitlines() if line.lstrip().startswith("*")]
    if len(active) != 1 or not safety.is_component_name(active[0]):
        raise tagged(dev.DevelopmentError("ADAPT could not confirm which backup transport is active."), "device.command_failed")
    return active[0]


def _change(session: dev.Session, package: str, original: str, *args: str) -> tuple[bool, str]:
    """Run only the package-scoped mutations and the two allowed transport selections."""
    dev.validate_package(package)
    if not safety.is_component_name(original) or args not in {
        ("bmgr", "transport", LOCAL), ("bmgr", "transport", original), ("bmgr", "backupnow", package),
        ("am", "force-stop", "--user", "0", package), ("pm", "clear", "--user", "0", package),
        ("bmgr", "restore", "1", package), ("bmgr", "wipe", LOCAL, package),
    }:
        raise tagged(dev.DevelopmentError("ADAPT refused an unexpected backup command."), "input.adb_args_refused")
    argv = safety.validate_adb_args(["-s", session.serial, "shell", *args], allow_destructive=args[:2] == ("pm", "clear"))
    # Backup and restore can outlast Session.query's timeout. Keep Ctrl+C from killing their ADB client.
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        result = subprocess.run([str(session.adb), *argv], capture_output=True, text=True, encoding="utf-8", errors="strict",
                                timeout=CHANGE_TIMEOUT, check=False, **group)
    except subprocess.TimeoutExpired:
        return False, "The phone did not answer in time."
    except (OSError, UnicodeError):
        return False, "The phone's answer could not be read."
    stdout, stderr = result.stdout or "", result.stderr or ""
    if len(stdout) + len(stderr) > MAX_OUTPUT:
        return False, "The phone's answer was too large."
    denied = re.search(r"(?im)permission deni|securityexception|not permitted|access denied|^\s*error:", stdout + "\n" + stderr)
    return result.returncode == 0 and not denied, stdout if not stderr.strip() else f"{stdout}\n{stderr}"


def _backup_result(ok: bool, text: str, package: str) -> tuple[bool, str]:
    rows = re.findall(rf"(?m)^[ \t]*Package {re.escape(package)} with result: ([^\r\n]+)$", text)
    finish = re.findall(r"(?m)^[ \t]*Backup finished with result: ([^\r\n]+)$", text)
    if ok and rows == ["Success"] and finish in ([], ["Success"]):
        return True, "Android reported that the app's backup succeeded."
    why = next((row for row in [*rows, *finish] if row != "Success"), None)
    if why is None and not (rows or finish):
        why = text
    return False, (clean_device_text(why, 300) or "Android did not report a successful backup for this exact app.")


def _restore_result(ok: bool, text: str) -> str:
    lines = text.strip().splitlines()
    if lines and lines[-1].strip() == "done":
        lines.pop()
    finished = [line.strip() for line in lines if line.lstrip().startswith("restoreFinished:")]
    if len(finished) == 1 and lines[-1].strip() == finished[0]:
        if ok and finished[0] == "restoreFinished: 0":
            return "restored"
        if re.fullmatch(r"restoreFinished: -?[1-9][0-9]{0,9}", finished[0]):
            return "failed"
    return "unconfirmed"


def _erase_and_restore(session: dev.Session, package: str, original: str, report: dict[str, Any]) -> bool:
    """Attempt restore even when the clear's outcome is unknown or a cancellation interrupts it."""
    interrupted = False
    report["clear"] = "unknown"
    try:
        ok, text = _change(session, package, original, "pm", "clear", "--user", "0", package)
        if ok and text.strip() == "Success":
            report["clear"] = "erased"
    except KeyboardInterrupt:
        interrupted = True
    finally:
        try:
            report["restore"] = _restore_result(*_change(session, package, original, "bmgr", "restore", "1", package))
        except KeyboardInterrupt:
            interrupted = True
            report["restore"] = _restore_result(*_change(session, package, original, "bmgr", "restore", "1", package))
    return interrupted


def _cleanup(session: dev.Session, package: str, original: str, report: dict[str, Any]) -> None:
    cleanup = report["cleanup"]
    try:
        if report["backup"] != "not_attempted":
            try:
                ok, text = _change(session, package, original, "bmgr", "wipe", LOCAL, package)
                wiped = ok and text.strip() == f"Wiped backup data for {package} on {LOCAL}"
            except (Exception, KeyboardInterrupt):  # noqa: BLE001 - still put back the transport after any wipe error
                wiped = False
            cleanup["wipe"] = "accepted" if wiped else "unconfirmed"
    finally:
        cleanup["transport"] = "unconfirmed"
        for _ in range(trial_run.RESTORE_ATTEMPTS):
            try:
                _change(session, package, original, "bmgr", "transport", original)
                restored = _active_transport(session) == original
            except (Exception, KeyboardInterrupt):  # noqa: BLE001 - retry an uncertain transport restore
                restored = False
            if restored:
                cleanup["transport"] = "restored"
                break


def _run_flow(session: dev.Session, serial: str, package: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    outcome = rapid._run_once(session.adb, serial, package, steps)
    if failed := outcome.get("failed_step"):
        for key in ("label", "error"):
            failed[key] = clean_device_text(failed.get(key), 300) or None
    return outcome


def _verify_restore(session: dev.Session, serial: str, package: str, original: str, steps: list[dict[str, Any]],
                    report: dict[str, Any], ctrl_c: trial_run._CtrlC) -> tuple[str, str]:
    def change(*args: str) -> tuple[bool, str]:
        return _change(session, package, original, *args)

    report["mutations"].append({"action": "select_backup_transport", "transport": LOCAL})
    ok, _ = change("bmgr", "transport", LOCAL)
    if not ok or _active_transport(session) != LOCAL:
        return "refused", "ADAPT could not select and confirm the phone's local backup transport."
    if ctrl_c.count:
        raise KeyboardInterrupt
    report["backup"] = "unconfirmed"
    report["mutations"].append({"action": "back_up_app", "package": package})
    ok, reason = _backup_result(*change("bmgr", "backupnow", package), package)
    if not ok:
        return "backup_refused", f"Android did not back up the app. {reason}"
    report["backup"] = "succeeded"
    if ctrl_c.count:
        raise KeyboardInterrupt
    if _active_transport(session) != LOCAL:
        return "refused", "The backup transport changed before ADAPT could erase the app's data."
    ok, text = change("am", "force-stop", "--user", "0", package)
    if not ok or text.strip():
        return "refused", "ADAPT could not confirm that Android stopped the app before erasing its data."
    report["mutations"].append({"action": "force_stop_app", "package": package})
    if ctrl_c.count:
        raise KeyboardInterrupt
    report["mutations"].append({"action": "clear_and_restore_app_data", "package": package})
    interrupted = _erase_and_restore(session, package, original, report)
    if report["restore"] != "restored":
        return "data_lost", _loss_summary(report)
    if interrupted or ctrl_c.count:
        raise KeyboardInterrupt
    if report["clear"] != "erased":
        return "failed", "Android reported a successful restore, but ADAPT could not confirm that the app's data was erased first."
    report["flow_result"] = ctrl_c.stoppable(lambda: _run_flow(session, serial, package, steps))
    if report["flow_result"]["status"] != "passed":
        return "failed", "The flow did not pass after Android restored the app."
    return "passed", "The flow passed after Android erased and restored the app's data."


def _loss_summary(report: dict[str, Any]) -> str:
    if report["clear"] == "erased":
        if report["restore"] == "failed":
            return "The app's data was erased and did not come back. Android reported a restore failure."
        return "The app's data was erased. Android did not report a successful restore, so the data may be lost."
    return "ADAPT could not confirm whether Android erased the app's data, and Android did not report a successful restore."


def _run(session: dev.Session, serial: str, package: str, original: str, steps: list[dict[str, Any]],
         report: dict[str, Any]) -> dict[str, Any]:
    with trial_run._CtrlC() as ctrl_c:
        # Without this first run, a failure at the end could be the flow's own fault. Opening the app also matters:
        # Android does not back up an app that has not been opened since it was stopped.
        report["flow_before"] = ctrl_c.stoppable(lambda: _run_flow(session, serial, package, steps))
        if ctrl_c.count:
            return _result(report, "cancelled", "You stopped the backup check. Nothing was erased.")
        if report["flow_before"]["status"] != "passed":
            return _result(report, "refused", "The flow does not pass with the app's data as it is now, so ADAPT erased nothing.")
        try:
            status, summary = _verify_restore(session, serial, package, original, steps, report, ctrl_c)
        except KeyboardInterrupt:
            status, summary = "cancelled", "You stopped the backup check."
        except Exception as exc:  # noqa: BLE001 - cleanup and data loss reporting also cover unexpected errors
            status, summary = "refused", clean_device_text(str(exc), 300) or "ADAPT could not finish the backup check."
        finally:
            _cleanup(session, package, original, report)
        if report["clear"] != "not_attempted" and report["restore"] != "restored":
            status, summary = "data_lost", _loss_summary(report)
        elif ctrl_c.count and status not in {"data_lost", "cancelled"}:
            status, summary = "cancelled", "You stopped the backup check."
        if status == "cancelled" and report["restore"] == "restored":
            summary += " Android reported a successful restore of the app's data."
        if report["cleanup"]["wipe"] == "unconfirmed":
            summary += " ADAPT could not confirm that Android accepted the request to remove the local backup."
            if status == "passed":
                status = "failed"
        if report["cleanup"]["transport"] != "restored":
            status = "transport_not_restored"
            summary += " ADAPT could not confirm that the original backup transport is active. Run the recovery command."
            argv = [str(session.adb), "-s", serial, "shell", "bmgr", "transport", original]
            report["recovery_command"] = ("& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
                                          if os.name == "nt" else shlex.join(argv))
    return _result(report, status, summary)


def backup_check(serial: str, package: str, flow: Path) -> dict[str, Any]:
    """Back up, erase, restore and run the checking flow, then put the transport back."""
    name, steps = _checked(serial, package, flow)
    session = dev.Session(serial)
    user = app_checks._read(session, ["shell", "am", "get-current-user"], "The current Android user could not be read.")
    if user != "0":
        raise tagged(dev.DevelopmentError("Switch to Android user 0 to run the backup check."), "app.user_unobserved")
    hardware = app_checks._read(session, ["shell", "getprop", "ro.serialno"], "The phone's hardware serial could not be read.")
    fingerprint = app_checks._read(session, ["shell", "getprop", "ro.build.fingerprint"], "The phone's Android build could not be read.")
    if not (0 < len(hardware) <= 256 and 0 < len(fingerprint) <= 2048 and all(
            field.isprintable() and field.lower() not in {"null", "unknown"} for field in (hardware, fingerprint))):
        raise tagged(dev.DevelopmentError("ADAPT could not confirm the phone's hardware serial and Android build."), "device.command_failed")
    identity = dev_options.DeviceIdentity(hardware, fingerprint, 0)
    with trial_run.reserve(identity, client="adapt app backup-check"):
        _check_app(session, package)
        enabled = app_checks._read(session, ["shell", "bmgr", "enabled"], "ADAPT could not read whether Android backup is enabled.")
        if enabled == "Backup Manager currently disabled":
            raise tagged(dev.DevelopmentError("Android backup is turned off on this phone."), "app.validation_failed")
        if enabled != "Backup Manager currently enabled":
            raise tagged(dev.DevelopmentError("ADAPT could not confirm that Android backup is enabled."), "device.command_failed")
        original = _active_transport(session)
        report = {"schema_version": 1, "serial": serial, "package": package, "flow": clean_device_text(name),
                  "android_user": 0, "original_transport": original, "local_transport": LOCAL, "mutations": [], "flow_before": None, "flow_result": None,
                  "backup": "not_attempted", "clear": "not_attempted", "restore": "not_attempted",
                  "cleanup": {"wipe": "not_needed", "transport": "not_needed"}}
        return _run(session, serial, package, original, steps, report)


@dev.app_app.command("backup-check")
def backup_check_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your debuggable app's exact Android application ID."),
    flow: Path = _FLOW,
    yes: bool = typer.Option(False, "--yes", help="Run on the phone. Also requires --erase-app-data."),
    erase_app_data: bool = typer.Option(False, "--erase-app-data", help="Allow erasing the app's data. Also requires --yes."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Back up and erase a debug app, then run a flow to check whether its data came back."""
    try:
        if yes != erase_app_data:
            raise tagged(dev.DevelopmentError("Pass both --yes and --erase-app-data to run the backup check."), "app.trial_options_invalid")
        report = (backup_check if yes else backup_check_preview)(serial, package, flow)
        failure_id = FAILURES.get(report["status"])
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        summary = clean_device_text(str(exc), 300)
        report = _result({"schema_version": 1, "mutations": [], "warning": WARNING, "error": summary}, "refused", summary)
        failure_id = classify(exc)
    except KeyboardInterrupt:
        report = _result({"schema_version": 1, "mutations": []}, "cancelled", "You stopped the backup check.")
        failure_id = None
    context = FailureContext.from_runtime(command="app backup-check")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        if "warning" in report:
            typer.echo(report["warning"])
        typer.echo(report["summary"])
        if report.get("recovery_command"):
            typer.echo(report["recovery_command"])
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
