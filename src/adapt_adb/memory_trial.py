"""`adapt app memory-trial`: run an app's flow at its normal limit and a lower limit.

Android's memory limiter: https://source.android.com/docs/core/perf/memory-limiter
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer

from adapt_adb import app_checks, dev_options, rapid, trial_run
from adapt_adb import development as dev
from adapt_adb.app_evidence import (
    AppEvidenceError,
    clean_device_text,
    parse_exit_info_records,
)
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)

EXIT_CODES = {"preview": 0, "passed": 0, "over_limit": 1, "failed": 1, "not_tried": 2, "not_restored": 1, "cancelled": 130}
FAILURES = {"not_tried": "app.trial_blocked", "not_restored": "app.memory_trial_not_restored"}
LIMITER = ["shell", "am", "memory-limiter"]
LIMIT_NOTE = "Android can remove the temporary limit if all of the app's processes exit."
_FLOW = typer.Option(..., "--flow", help="The flow file to run twice.")


def _checked(serial: str, package: str, flow: Path, limit: int) -> tuple[str, list[dict[str, Any]]]:
    validate_target(serial)
    dev.validate_package(package)
    if type(limit) is not int or not 128 <= limit <= 16384:
        raise tagged(dev.DevelopmentError("Choose a memory limit from 128 to 16384 MB."), "app.trial_options_invalid")
    return rapid._load_journey(flow, package, serial)


def _result(report: dict[str, Any], status: str, summary: str) -> dict[str, Any]:
    return {**report, "status": status, "exit_code": EXIT_CODES[status], "summary": summary}


def memory_trial_preview(serial: str, package: str, flow: Path, limit: int) -> dict[str, Any]:
    """Preview the trial without contacting the phone."""
    name, _ = _checked(serial, package, flow, limit)
    return _result({"schema_version": 1, "serial": serial, "package": package, "flow": clean_device_text(name),
                    "limit_mb": limit, "mutations": [], "device_access": False}, "preview",
                   f"Run the flow at the normal limit, run it again at {limit} MB, then remove the temporary limit. "
                   "Android can immediately close the app if it already uses more. Add --yes to run it.")


def _check_app(session: dev.Session, package: str, user: int, uid: int) -> None:
    text = app_checks._read(session, ["shell", "pm", "list", "packages", "-3", "--user", str(user), package],
                            "ADAPT could not check whether this is a user-installed app.")
    if f"package:{package}" not in text.splitlines():
        raise tagged(dev.DevelopmentError("The memory trial needs a user-installed app."), "app.validation_failed")
    text = app_checks._read(session, ["shell", "pm", "list", "packages", "-U", "--uid", str(uid)],
                            "ADAPT could not check which apps use this UID.")
    if text.strip() != f"package:{package} uid:{uid}":
        raise tagged(dev.DevelopmentError("ADAPT could not confirm that only this app uses its UID."), "app.validation_failed")


def _on_screen_limit(session: dev.Session, uid: int) -> int:
    text = app_checks._read(session, [*LIMITER, "status"], "Android's memory limiter did not answer.")
    state = app_checks.parse_limiter_status(text)
    limit = state["limits"].get("on_screen", {}).get("closed_above_mb")
    ignored = state["ignored"] or ""
    if state["enforced"] is not True or not limit or not re.fullmatch(r"none|[0-9]{1,10}|\[[0-9]{1,10}\]", ignored):
        raise tagged(dev.DevelopmentError("ADAPT could not confirm that Android enforces a memory limit for this app."),
                     "app.trial_blocked")
    if app_checks._is_exempt(ignored, uid):
        raise tagged(dev.DevelopmentError("Android's memory limiter excludes this app."), "app.trial_blocked")
    return limit


def _change(session: dev.Session, *args: str) -> None:
    """Send only the two UID override forms and sync."""
    if args != ("sync",) and not (len(args) == 4 and args[:2] == ("manual", "-u") and
                                   re.fullmatch(r"[0-9]{1,10}", args[2]) and re.fullmatch(r"none|[0-9]{1,5}MB", args[3])):
        raise tagged(dev.DevelopmentError("ADAPT refused an unexpected memory limiter command."), "input.adb_args_refused")
    problem = "Android did not accept the memory limiter command."
    text = app_checks._read(session, [*LIMITER, *args], problem)
    if re.search(r"(?mi)^\s*(?:unknown command|usage:|failed\b|error\b|failure\b)", text):
        raise tagged(dev.DevelopmentError(problem), "device.command_failed")


def _in_force(session: dev.Session, uid: int, limit: int) -> bool | None:
    """Whether the kernel holds the app to exactly this limit now. None when the phone does not show it."""
    text = session.query(["shell", "cat", f"/sys/fs/cgroup/apps/uid_{uid}/memory.max"])["text"] or ""
    return int(text) == limit * 1024 * 1024 if re.fullmatch(r"[0-9]{1,19}", text) else False if text == "max" else None


def _limit_hits(session: dev.Session, uid: int) -> int | None:
    """How often the kernel slowed the app down at its limit since the app started."""
    text = session.query(["shell", "cat", f"/sys/fs/cgroup/apps/uid_{uid}/memory.events"])["text"] or ""
    found = re.search(r"(?m)^high ([0-9]{1,18})$", text)
    return int(found[1]) if found else None


def _restore(session: dev.Session, uid: int) -> tuple[bool, bool]:
    interrupted = False
    for _ in range(trial_run.RESTORE_ATTEMPTS):
        accepted = True
        for args in (("manual", "-u", str(uid), "none"), ("sync",)):
            try:
                _change(session, *args)
            except KeyboardInterrupt:
                interrupted, accepted = True, False
            except Exception:  # noqa: BLE001 - even a broken connection needs a recovery report
                accepted = False
        if accepted:
            return True, interrupted
    return False, interrupted


def _exit_record(session: dev.Session, package: str, uid: int) -> tuple[bool, dict[str, Any] | None]:
    result = session.query(["shell", "dumpsys", "activity", "exit-info", package])
    if result["status"] != "observed":
        return False, None
    text = result["text"].strip()
    header = "ACTIVITY MANAGER PROCESS EXIT INFO (dumpsys activity exit-info)"
    if not text or re.fullmatch(re.escape(header) + r"\s+Last Timestamp of Persistence Into Persistent Storage: [0-9 .:-]+", text):
        return True, None
    sections = re.split(r"(?m)^ *Historical Process Exit for uid=([0-9]{1,10})[ \t]*$", text)
    blocks = [section for owner, section in zip(sections[1::2], sections[2::2]) if int(owner) == uid]
    if not blocks:
        return bool(header in text and len(sections) > 1), None
    try:
        _, last = parse_exit_info_records("\n".join(blocks), package)
    except AppEvidenceError:
        return False, None
    return last is not None, last


def _trial_exit(session: dev.Session, package: str, uid: int, before: tuple[bool, dict[str, Any] | None]) -> dict[str, Any]:
    known, latest = _exit_record(session, package, uid)
    if not (known and before[0]):
        return {"status": "unknown", "memory_limited": None}
    earlier = before[1]
    if latest is None or (earlier and (latest["year"], latest["at"]) <= (earlier["year"], earlier["at"])):
        return {"status": "no_new_record", "memory_limited": None}
    return {"status": "observed", "memory_limited": latest["memory_limited"], "at": latest["at"], "reason": latest["reason"]}


def _warn_usage(session: dev.Session, package: str, limit: int, report: dict[str, Any], warn: Callable[[str], None]) -> None:
    result = session.query(["shell", "dumpsys", "meminfo", package])
    budget = app_checks.parse_budget(result["text"]) if result["status"] == "observed" else None
    used = budget["used_kb"] if budget else None
    if used is not None and used > limit * 1024 and "warning" not in report:
        report["warning"] = f"The app already uses more than {limit} MB. Android will close it as soon as the lower limit is applied."
        warn(report["warning"])


def _recovery(session: dev.Session, serial: str, uid: int) -> list[str]:
    commands = [[str(session.adb), "-s", serial, *LIMITER, *args] for args in (("manual", "-u", str(uid), "none"), ("sync",))]
    if os.name == "nt":
        return ["& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command) for command in commands]
    return [shlex.join(command) for command in commands]


def _run_flow(session: dev.Session, serial: str, package: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    outcome = rapid._run_once(session.adb, serial, package, steps)
    if failed := outcome.get("failed_step"):
        for key in ("label", "error"):
            failed[key] = clean_device_text(failed.get(key), 300) or None
    return outcome


def _run(session: dev.Session, serial: str, package: str, user: int, uid: int, limit: int, steps: list[dict[str, Any]],
         report: dict[str, Any], warn: Callable[[str], None]) -> dict[str, Any]:
    with trial_run._CtrlC() as ctrl_c:
        _warn_usage(session, package, limit, report, warn)
        report["baseline"] = ctrl_c.stoppable(lambda: _run_flow(session, serial, package, steps))
        if ctrl_c.count:
            raise KeyboardInterrupt
        if report["baseline"]["status"] != "passed":
            return _result(report, "not_tried", "The flow did not pass at the normal limit, so ADAPT stopped the trial.")

        current_user = app_checks._read(session, ["shell", "am", "get-current-user"], "The current Android user could not be read.")
        if current_user != str(user) or dev.package_installation(session, package, user)[:2] != ("installed", uid):
            return _result(report, "not_tried", "The app or the current Android user changed during the first run.")
        _check_app(session, package, user, uid)
        _warn_usage(session, package, limit, report, warn)
        before = _exit_record(session, package, uid)
        if ctrl_c.count:
            raise KeyboardInterrupt

        cancelled = False
        try:
            report["mutations"].append({"action": "set_memory_limit", "uid": uid, "limit_mb": limit})
            _change(session, "manual", "-u", str(uid), f"{limit}MB")
            _change(session, "sync")
            report["limit_applied"] = _in_force(session, uid, limit)
            if report["limit_applied"] is False:
                raise tagged(dev.DevelopmentError("The phone still shows another limit for the app."), "device.command_failed")
            hits = _limit_hits(session, uid)
            report["trial"] = ctrl_c.stoppable(lambda: _run_flow(session, serial, package, steps))
            report["limit_at_end"] = _in_force(session, uid, limit)
            after = _limit_hits(session, uid)
            report["limit_hits"] = after - hits if hits is not None and after is not None and after >= hits else None
        except KeyboardInterrupt:
            cancelled = True
        except Exception as exc:  # noqa: BLE001 - report the outcome only after removing the limit
            report["change_error"] = clean_device_text(str(exc), 300)
        finally:
            accepted, interrupted = _restore(session, uid)
            report["restore"] = "not_accepted" if not accepted else (
                "confirmed" if _in_force(session, uid, limit) is False else "sent_and_accepted")
        if not accepted:
            report["recovery_commands"] = _recovery(session, serial, uid)
            return _result(report, "not_restored", "ADAPT could not remove the temporary limit. Run the recovery commands. "
                           "Restarting the phone also removes it.")
        if cancelled or interrupted or ctrl_c.count:
            return _result(report, "cancelled", "You stopped the trial. Android accepted the command to remove the temporary limit.")
        if report.get("change_error") is not None:
            return _result(report, "not_tried", "ADAPT could not apply the lower limit. " + report["change_error"])
        try:
            report["last_exit"] = _trial_exit(session, package, uid, before)
        except KeyboardInterrupt:
            cancelled = True
        if cancelled or ctrl_c.count:
            return _result(report, "cancelled", "You stopped the trial. Android accepted the command to remove the temporary limit.")
        if report["last_exit"]["memory_limited"]:
            return _result(report, "over_limit", "Android closed the app for exceeding its memory limit during the trial.")
        if report["trial"]["status"] != "passed":
            return _result(report, "failed", "The flow did not pass at the lower limit.")
        if report["limit_at_end"] is False:
            return _result(report, "not_tried", "The flow passed, but Android dropped the lower limit during the run, so this proves "
                           "nothing. It does that when the app closes completely.")
        if report["limit_applied"] is None:
            return _result(report, "passed", "Both flows passed. Android accepted the lower limit before the second run.")
        summary = f"Both flows passed. The phone held the app to {limit} MB during the second run."
        if report["limit_hits"] is not None:
            summary += (" The app never reached that limit." if not report["limit_hits"]
                        else " The app reached that limit, and Android slowed it down.")
        return _result(report, "passed", summary)


def memory_trial(serial: str, package: str, flow: Path, limit: int, *, warn: Callable[[str], None] = lambda _: None) -> dict[str, Any]:
    """Run the two flows and remove the override after every attempted change."""
    name, steps = _checked(serial, package, flow, limit)
    session, app, api = app_checks._open(serial, package)
    if api < app_checks.FIRST_LIMITER_API:
        raise tagged(dev.DevelopmentError("The memory trial needs Android 17 or newer."), "app.trial_blocked")
    uid, user = app["uid"], app["android_user"]
    if uid is None:
        raise tagged(dev.DevelopmentError("ADAPT could not read the app's UID."), "app.validation_failed")
    hardware = app_checks._read(session, ["shell", "getprop", "ro.serialno"], "The phone's hardware serial could not be read.")
    fingerprint = app_checks._read(session, ["shell", "getprop", "ro.build.fingerprint"], "The phone's Android build could not be read.")
    if not (0 < len(hardware) <= 256 and 0 < len(fingerprint) <= 2048 and all(
            field.isprintable() and field.lower() not in {"null", "unknown"} for field in (hardware, fingerprint))):
        raise tagged(dev.DevelopmentError("ADAPT could not confirm the phone's hardware serial and Android build."), "device.command_failed")
    identity = dev_options.DeviceIdentity(hardware, fingerprint, user)
    with trial_run.reserve(identity, client="adapt app memory-trial"):
        _check_app(session, package, user, uid)
        normal = _on_screen_limit(session, uid)
        if limit >= normal:
            raise tagged(dev.DevelopmentError(f"Choose a limit below the phone's on-screen limit of {normal} MB."), "app.trial_options_invalid")
        report = {"schema_version": 1, **app, "api_level": api, "flow": clean_device_text(name), "limit_mb": limit,
                  "normal_limit_mb": normal, "baseline": None, "trial": None, "last_exit": None,
                  "limit_applied": None, "limit_at_end": None, "limit_hits": None,
                  "restore": "not_needed", "mutations": [], "note": LIMIT_NOTE}
        try:
            return _run(session, serial, package, user, uid, limit, steps, report, warn)
        except KeyboardInterrupt:
            return _result(report, "cancelled", "You stopped the trial before ADAPT set the temporary limit.")


@dev.app_app.command("memory-trial")
def memory_trial_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your app's exact Android application ID."),
    flow: Path = _FLOW,
    limit: int = typer.Option(..., "--limit", help="Temporary limit in MB, from 128 to 16384."),
    yes: bool = typer.Option(False, "--yes", help="Run the trial on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Check whether your app's flow still works with a lower memory limit."""
    try:
        report = (memory_trial(serial, package, flow, limit, warn=lambda line: typer.echo(line, err=True)) if yes
                  else memory_trial_preview(serial, package, flow, limit))
        failure_id = FAILURES.get(report["status"])
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        summary = clean_device_text(str(exc), 300)
        report = _result({"schema_version": 1, "mutations": [], "error": summary}, "not_tried", summary)
        failure_id = classify(exc)
    except KeyboardInterrupt:
        report = _result({"schema_version": 1, "mutations": []}, "cancelled", "You stopped the trial.")
        failure_id = None
    context = FailureContext.from_runtime(command="app memory-trial")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        typer.echo(report["summary"])
        if report.get("restore") == "confirmed" and report["status"] != "cancelled":
            typer.echo("The temporary limit is gone.")
        if report.get("restore") == "sent_and_accepted" and report["status"] != "cancelled":
            typer.echo("Android accepted the command to remove the temporary limit.")
        if report.get("trial") is not None:
            if (report.get("last_exit") or {}).get("status") == "unknown":
                typer.echo("ADAPT could not confirm whether Android recorded an app exit during the trial.")
            typer.echo(report["note"])
        for command in report.get("recovery_commands", []):
            typer.echo(command)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
