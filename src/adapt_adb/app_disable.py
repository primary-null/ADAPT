"""Disable and restore preinstalled apps for the current Android user.

Android Debug Bridge: https://developer.android.com/tools/adb
Package states: https://developer.android.com/reference/android/content/pm/PackageManager
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import validate_target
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

MAX_PACKAGES = 20
MAX_SNAPSHOT = 64 * 1024
TOOL = "adapt app disable"
NOTE = "A disabled app keeps its data. A phone update can turn it on again."
_USER = re.compile(r"[0-9]{1,5}")
_STATES = {"disable-user": "disabled-user", "enable": "enabled", "default-state": "default"}
_RESTORE = {0: "default-state", 1: "enable"}

# Disabling these can break essential phone functions, including the ability to recover through ADB.
PROTECTED = frozenset({
    "android", "com.android.systemui", "com.android.settings", "com.android.phone", "com.android.server.telecom",
    "com.android.shell", "com.android.packageinstaller", "com.google.android.packageinstaller",
    "com.android.permissioncontroller", "com.google.android.permissioncontroller", "com.android.externalstorage",
    "com.android.bluetooth", "com.google.android.bluetooth", "com.android.nfc", "com.android.keychain",
    "com.android.certinstaller", "com.android.webview", "com.google.android.webview", "com.google.android.gms",
    "com.google.android.gsf", "com.android.vending", "com.android.se", "com.android.emergency",
    "com.google.android.apps.safetyhub", "com.samsung.android.app.telephonyui", "com.samsung.android.dialer",
    "com.sec.android.app.launcher", "com.android.location.fused",
    # Built-in launchers also draw Recents and the gestures, even when another home app is in use.
    "com.google.android.apps.nexuslauncher", "com.android.launcher", "com.android.launcher3", "com.miui.home",
    "com.mi.android.globallauncher", "net.oneplus.launcher", "com.oppo.launcher", "com.motorola.launcher3",
    "com.nothing.launcher",
})
PROTECTED_PREFIXES = (
    "com.android.providers.", "com.android.networkstack", "com.google.android.networkstack",
    "com.samsung.android.knox", "com.sec.android.provider",
    "com.android.cellbroadcast", "com.google.android.cellbroadcast", "com.android.wifi", "com.google.android.wifi",
)


def _protected(package: str) -> bool:
    return package in PROTECTED or package.startswith(PROTECTED_PREFIXES)


def _read(session: dev.Session, args: list[str], problem: str, failure_id: str = "device.command_failed") -> str:
    result = session.query(["shell", *args])
    if result["status"] != "observed" or not isinstance(result["text"], str):
        raise tagged(dev.DevelopmentError(problem), query_failure_id(result["status"], failure_id))
    return result["text"]


def _user(session: dev.Session) -> int:
    problem = "The current Android user could not be read."
    value = _read(session, ["am", "get-current-user"], problem, "app.user_unobserved")
    if not _USER.fullmatch(value):
        raise tagged(dev.DevelopmentError(problem), "app.user_unobserved")
    return int(value)


def _phone_hash(session: dev.Session) -> str:
    problem = "The phone's hardware serial could not be read."
    value = _read(session, ["getprop", "ro.serialno"], problem)
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) or value.lower() in {"unknown", "null", "none"}:
        raise tagged(dev.DevelopmentError(problem), "device.command_failed")
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _package_name(value: str) -> bool:
    return value == "android" or (len(value) <= 255 and dev.PACKAGE_RE.fullmatch(value) is not None)


def _component_package(value: str) -> str | None:
    package, _, component = value.partition("/")
    if _package_name(package) and re.fullmatch(r"\.?[A-Za-z_$][A-Za-z0-9_.$]{0,511}", component):
        return package
    return None


def _role_packages(session: dev.Session, user: int) -> dict[str, str]:
    active: dict[str, str] = {}
    checks = [
        ("home app", ["cmd", "package", "resolve-activity", "--brief", "--user", str(user),
                      "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME"]),
        ("keyboard", ["settings", "--user", str(user), "get", "secure", "default_input_method"]),
        ("default phone app", ["cmd", "role", "get-role-holders", "--user", str(user), "android.app.role.DIALER"]),
        ("default messaging app", ["cmd", "role", "get-role-holders", "--user", str(user), "android.app.role.SMS"]),
        ("enabled accessibility service",
         ["settings", "--user", str(user), "get", "secure", "enabled_accessibility_services"]),
    ]
    for label, args in checks:
        problem = f"ADAPT could not check which app is the {label}."
        text = _read(session, args, problem)
        if label == "home app":
            lines = text.splitlines()
            packages = [_component_package(lines[-1])] if lines else [None]
        elif label == "keyboard":
            packages = [_component_package(text)]
        elif label == "enabled accessibility service":
            packages = [_component_package(value) for value in text.split(":")] if text not in {"", "null"} else []
        else:
            packages = [value if _package_name(value) else None for value in text.split(";")] if text else []
        if None in packages:
            raise tagged(dev.DevelopmentError(problem), "device.command_failed")
        active.update((package, label) for package in packages if package is not None)
    return active


def _listed(session: dev.Session, user: int, package: str, flag: str) -> bool | None:
    result = session.query(["shell", "pm", "list", "packages", flag, "--user", str(user), package])
    if result["status"] != "observed" or not isinstance(result["text"], str):
        return None
    found = 0
    for line in result["text"].splitlines():
        prefix, _, name = line.strip().partition(":")
        if prefix != "package" or not _package_name(name) or package not in name:
            return None
        found += name == package
    return bool(found) if found <= 1 else None


def parse_user_state(text: str, package: str, user: int) -> int | None:
    """Read the direct User row under the installed package, skipping the factory copy."""
    text = re.split(r"(?m)^Hidden system packages:[ \t]*$", text, maxsplit=1)[0]
    headers = list(re.finditer(r"(?m)^( *)Package \[" + re.escape(package) + r"\] \([^\n)]+\):[ \t]*$", text))
    if len(headers) != 1:
        return None
    header = headers[0]
    indent = len(header[1])
    field_indent = None
    states = []
    for line in text[header.end():].splitlines():
        if not line.strip():
            continue
        line_indent = len(line) - len(line.lstrip(" "))
        if line_indent <= indent:
            break
        if field_indent is None:
            if line_indent not in {indent + 1, indent + 2}:
                return None
            field_indent = line_indent
        if line_indent == field_indent and line.lstrip(" ").startswith(f"User {user}:"):
            values = re.findall(r"(?:^|\s)enabled=(\S+)", line)
            states.append(int(values[0]) if len(values) == 1 and values[0] in {"0", "1", "2", "3", "4"}
                          and not re.search(r"\binstalled=false\b", line) else None)
    return states[0] if len(states) == 1 else None


def _state(session: dev.Session, user: int, package: str) -> int | None:
    result = session.query(["shell", "dumpsys", "package", package])
    if result["status"] != "observed" or not isinstance(result["text"], str):
        return None
    return parse_user_state(result["text"], package, user)


def _change(session: dev.Session, args: list[str]) -> bool:
    """Only these three per-user package changes can reach ADB."""
    if (len(args) != 6 or args[:2] != ["shell", "pm"] or args[2] not in _STATES
            or args[3] != "--user" or not _USER.fullmatch(args[4]) or _protected(args[5])):
        raise tagged(dev.DevelopmentError("ADAPT refused an unexpected package change."), "app.validation_failed")
    dev.validate_package(args[5])
    result = session.query(args)
    return result["status"] == "observed" and result["text"] == f"Package {args[5]} new state: {_STATES[args[2]]}"


def _check_package(session: dev.Session, user: int, package: str, roles: dict[str, str]) -> dict[str, Any]:
    row = {"package": package, "original": None, "allowed": False}
    if _protected(package):
        return {**row, "reason": "This app is protected."}
    if package in roles:
        return {**row, "reason": f"This app is the {roles[package]}."}
    system = _listed(session, user, package, "-s")
    if system is False:
        return {**row, "reason": "Only preinstalled apps can be disabled here. Use adapt app uninstall or the phone's "
                                 "settings for your own apps."}
    disabled = _listed(session, user, package, "-d")
    enabled = _listed(session, user, package, "-e")
    original = _state(session, user, package)
    row["original"] = original
    if system is not True or disabled is None or enabled is None or original is None:
        return {**row, "reason": "ADAPT could not verify this app's current state."}
    if original in {2, 3, 4} or (disabled and not enabled):
        return {**row, "reason": "This app is already off."}
    if disabled or not enabled:
        return {**row, "reason": "The phone gave inconsistent answers about this app's current state."}
    return {**row, "allowed": True}


def _snapshot_error(message: str) -> dev.DevelopmentError:
    return tagged(dev.DevelopmentError(message), "app.validation_failed")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError  # repeated snapshot field
    return result


def _load_snapshot(path: Path) -> dict[str, Any]:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError
        with path.open("rb") as file:
            raw = file.read(MAX_SNAPSHOT + 1)
        if len(raw) > MAX_SNAPSHOT:
            raise ValueError
        snapshot = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(snapshot, dict) or snapshot.keys() != {
            "schema_version", "tool", "created_at", "serial_sha256", "android_user", "packages",
        }:
            raise ValueError
        created = datetime.fromisoformat(snapshot["created_at"])
        if (type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1 or snapshot["tool"] != TOOL
                or created.tzinfo is None or "T" not in snapshot["created_at"]
                or not re.fullmatch(r"[a-f0-9]{64}", snapshot["serial_sha256"])
                or type(snapshot["android_user"]) is not int or not 0 <= snapshot["android_user"] <= 99999):
            raise ValueError
        rows = snapshot["packages"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PACKAGES:
            raise ValueError
        packages = set()
        for row in rows:
            if not isinstance(row, dict) or row.keys() != {"package", "original"}:
                raise ValueError
            package = dev.validate_package(row["package"])
            if _protected(package) or package in packages or type(row["original"]) is not int or row["original"] not in _RESTORE:
                raise ValueError
            packages.add(package)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise _snapshot_error("Use a valid app disable snapshot file of at most 64 KiB.") from exc
    return snapshot


def _save_snapshot(path: Path, phone_hash: str, user: int, rows: list[dict[str, Any]]) -> None:
    snapshot = {"schema_version": 1, "tool": TOOL, "created_at": datetime.now(UTC).isoformat(),
                "serial_sha256": phone_hash, "android_user": user,
                "packages": [{"package": row["package"], "original": row["original"]} for row in rows]}
    try:
        with path.open("x", encoding="utf-8") as file:
            json.dump(snapshot, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
    except OSError as exc:
        raise _snapshot_error("ADAPT could not save a new snapshot. Choose a new file on your computer.") from exc


def _report(status: str, code: int, summary: str, *, mutations: list[str] | None = None, **details: Any) -> dict[str, Any]:
    return {"schema_version": 1, "status": status, "exit_code": code, "summary": summary,
            "mutations": mutations or [], "note": NOTE, **details}


def _put_back(session: dev.Session, user: int, row: dict[str, Any]) -> int | None:
    package = row["package"]
    _change(session, ["shell", "pm", _RESTORE[row["original"]], "--user", str(user), package])
    return _state(session, user, package)


def _rollback(session: dev.Session, user: int, attempted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unresolved = []
    for row in reversed(attempted):
        package = row["package"]
        try:
            state = _state(session, user, package)
            if state == 3 or (state is None and row.get("state_after") == 3):
                state = _put_back(session, user, row)
        except KeyboardInterrupt:
            state = None
        row["state_after"] = state
        if state != row["original"]:
            unresolved.append({"package": package, "state": state})
    return unresolved


@operation("Checking preinstalled apps")
def disable_apps(serial: str, packages: list[str], snapshot: Path, *, yes: bool = False) -> dict[str, Any]:
    validate_target(serial)
    if not 1 <= len(packages) <= MAX_PACKAGES or len(set(packages)) != len(packages):
        raise _snapshot_error("Supply between 1 and 20 distinct packages.")
    for package in packages:
        if package != "android":
            dev.validate_package(package)
    if os.path.lexists(snapshot):
        raise _snapshot_error("Choose a new snapshot file. That path already exists.")
    if all(_protected(package) for package in packages):
        rows = [{"package": package, "allowed": False, "original": None, "reason": "This app is protected."} for package in packages]
        return _report("refused", 2, "ADAPT refused the batch.", packages=rows)

    session = dev.Session(serial)
    user = _user(session)
    try:
        roles = _role_packages(session, user)
    except dev.DevelopmentError as exc:
        rows = [{"package": package, "allowed": False, "original": None,
                 "reason": "This app is protected." if _protected(package) else clean_device_text(str(exc))}
                for package in packages]
        return _report("refused", 2, "ADAPT could not check all protected roles.", android_user=user, packages=rows,
                       failure_id=classify(exc))
    rows = [_check_package(session, user, package, roles) for package in packages]
    details = {"android_user": user, "packages": rows, "snapshot": clean_device_text(snapshot)}
    if any(not row["allowed"] for row in rows):
        return _report("refused", 2, "ADAPT refused the batch. Every package must pass the checks.", **details)
    if not yes:
        return _report("preview", 0, "Read-only preview. Use --yes to save the snapshot and disable these apps.", **details)

    _save_snapshot(snapshot, _phone_hash(session), user, rows)
    attempted = []
    cancelled = False
    unknown = False
    try:
        for row in rows:
            package = row["package"]
            if _user(session) != user:
                unknown = True
                break
            state = _state(session, user, package)
            if state != row["original"]:
                unknown = state is None
                break
            attempted.append(row)
            accepted = _change(session, ["shell", "pm", "disable-user", "--user", str(user), package])
            row["state_after"] = _state(session, user, package)
            if not accepted or row["state_after"] != 3:
                unknown = row["state_after"] is None
                break
        else:
            for row in rows:
                row["status"] = "disabled"
            return _report("disabled", 0, "Android confirmed that the apps are disabled.",
                           mutations=[f"Disabled {package}." for package in packages], **details)
    except KeyboardInterrupt:
        cancelled = True
    except dev.DevelopmentError:
        unknown = True
    unresolved = _rollback(session, user, attempted)
    code = 130 if cancelled else 2 if unknown or any(row["state"] is None for row in unresolved) else 1
    summary = "Disabling was cancelled." if cancelled else "Disabling did not complete."
    if unresolved:
        return _report("not_restored", code, summary + " Some original states could not be restored.",
                       remaining=unresolved, mutations=[f"Original state unconfirmed for {row['package']}." for row in unresolved],
                       **details)
    return _report("failed_restored", code, summary + " All attempted changes are back in their original state.", **details)


@operation("Checking disabled apps")
def restore_disabled(serial: str, snapshot: Path, *, yes: bool = False) -> dict[str, Any]:
    validate_target(serial)
    saved = _load_snapshot(snapshot)
    session = dev.Session(serial)
    user = _user(session)
    if user != saved["android_user"] or _phone_hash(session) != saved["serial_sha256"]:
        raise _snapshot_error("The snapshot must match the phone and its current Android user.")

    rows = saved["packages"]
    details = {"android_user": user, "packages": rows, "snapshot": clean_device_text(snapshot)}
    mutations = []
    try:
        for row in rows:
            package = row["package"]
            state = _state(session, user, package)
            row["state_before"] = state
            if state is None:
                row.update(status="unknown", reason="ADAPT could not verify this app's current state.")
            elif state != 3:
                row.update(status="conflict", reason="This app is no longer in the disabled-user state.")
            elif _listed(session, user, package, "-s") is not True:
                row.update(status="unknown", reason="ADAPT could not verify that this app is preinstalled.")
            elif not yes:
                row.update(status="allowed")
            elif _user(session) != user:
                row.update(status="unknown", reason="The current Android user changed.")
                break
            else:
                state = _state(session, user, package)
                if state is None:
                    row.update(status="unknown", reason="ADAPT could not verify this app's current state.")
                    continue
                if state != 3:
                    row.update(status="conflict", reason="This app is no longer in the disabled-user state.", state_before=state)
                    continue
                row.update(status="unknown", reason="ADAPT could not verify the result of the restore.", state_after=None)
                state = _put_back(session, user, row)
                row["state_after"] = state
                if state == row["original"]:
                    row["status"] = "restored"
                    del row["reason"]
                    mutations.append(f"Restored {package}.")
                elif state is not None:
                    row.update(status="not_restored", reason=f"Android reports state {state} after the restore attempt.")
    except dev.DevelopmentError as exc:
        row.update(status="unknown", reason=clean_device_text(str(exc)))
    except KeyboardInterrupt:
        if row.get("status") == "unknown" and "state_after" in row:
            try:
                row["state_after"] = _state(session, user, row["package"])
            except KeyboardInterrupt:
                pass
            if row["state_after"] == row["original"]:
                row["status"] = "restored"
                del row["reason"]
                mutations.append(f"Restored {row['package']}.")
        return _report("not_restored", 130, "Restoring was cancelled.", mutations=mutations, **details)
    if any(row.get("status") in {"unknown", "not_restored"} for row in rows):
        code = 2 if any(row.get("status") == "unknown" for row in rows) else 1
        summary = "ADAPT could not verify which apps can be restored." if not yes else "Some original states could not be restored or verified."
        return _report("not_restored", code, summary, mutations=mutations, **details)
    if any(row["status"] == "conflict" for row in rows):
        return _report("conflict", 1, "ADAPT skipped apps that have changed since disabling.", mutations=mutations, **details)
    if not yes:
        return _report("preview", 0, "Read-only preview. Use --yes to restore these apps.", **details)
    return _report("restored", 0, "Android confirmed that the apps returned to their original states.", mutations=mutations,
                   **details)


def _emit(action, json_output: bool, **kwargs: Any) -> None:
    context = FailureContext.from_runtime(command=current_command())
    try:
        report = action(**kwargs)
        failure_id = report.pop("failure_id", None)
        if failure_id is None and report["exit_code"] in {1, 2}:
            failure_id = "app.validation_failed" if report["status"] in {"conflict", "refused"} else "device.command_failed"
    except ValueError as exc:
        report = _report("refused", 2, clean_device_text(str(exc)))
        failure_id = classify(exc)
    except KeyboardInterrupt:
        report = _report("not_restored", 130, "The command was cancelled before any change was sent.")
        failure_id = None
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        typer.echo(report["summary"])
        for row in report.get("packages", []):
            result = row.get("reason") or row.get("status") or ("allowed" if row.get("allowed") else "not checked")
            typer.echo(f"  {row['package']}  {result}")
        for row in report.get("remaining", []):
            state = row["state"] if row["state"] is not None else "unknown"
            typer.echo(f"  {row['package']}  current state {state}")
        typer.echo(report["note"])
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])


_SERIAL = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`.")
_PACKAGE = typer.Option(..., "--package", help="Exact Android application ID. Repeat for up to 20 apps.")
_SNAPSHOT = typer.Option(..., "--snapshot", help="Path to the recovery snapshot on your computer.")
_YES = typer.Option(False, "--yes", help="Approve the package changes.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@dev.app_app.command("disable")
def disable_command(serial: str = _SERIAL, package: list[str] = _PACKAGE, snapshot: Path = _SNAPSHOT,
                    yes: bool = _YES, json_output: bool = _JSON) -> None:
    """Preview disabling preinstalled apps, then save their states and disable them with --yes."""
    _emit(disable_apps, json_output, serial=serial, packages=package, snapshot=snapshot, yes=yes)


@dev.app_app.command("restore-disabled")
def restore_disabled_command(serial: str = _SERIAL, snapshot: Path = _SNAPSHOT,
                             yes: bool = _YES, json_output: bool = _JSON) -> None:
    """Restore disabled apps from a snapshot for the same phone and Android user."""
    _emit(restore_disabled, json_output, serial=serial, snapshot=snapshot, yes=yes)
