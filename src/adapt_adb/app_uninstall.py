"""`adapt app uninstall`: remove one user-installed app after an explicit, version-bound approval.

Without `--yes` it only previews. Removal erases the app's data for every Android user and has no
undo, so approval is tied to the version code the preview showed. The guarded `adapt adb`
passthrough and the MCP tools still refuse `uninstall`.
"""
from __future__ import annotations

import re
import subprocess
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import tagged
from adapt_adb.progress import operation
from adapt_adb.safety import validate_adb_args

UNINSTALL_TIMEOUT = 60
ERASES = ("Uninstalling erases the app's data (saved logins, settings, files in its private storage) for every "
          "Android user on this phone. ADAPT makes no backup and cannot undo it.")


def _refused(message: str) -> dev.DevelopmentError:
    return tagged(dev.DevelopmentError(message + " Nothing was removed."), "app.uninstall_refused")


def _run_uninstall(session: dev.Session, package: str, version: int) -> str:
    """Run the one destructive command; the caller judges the outcome by looking at the phone again."""
    args = validate_adb_args(["-s", session.serial, "uninstall", "--versionCode", str(version), package], allow_destructive=True)
    try:
        result = subprocess.run([str(session.adb), *args], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", check=False, timeout=UNINSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"
    match = re.search(r"Failure \[([A-Z][A-Z0-9_]{0,80})", (result.stdout or "") + "\n" + (result.stderr or ""))
    if match:
        return match[1]
    if result.returncode == 0 and "Success" in (result.stdout or "").splitlines():
        return "success"
    return "failed"


def _users_with_app(session: dev.Session, package: str) -> list[int] | None:
    """Android users that have the app, or None when the phone's answer does not say."""
    dump = session.query(["shell", "dumpsys", "package", package])
    if dump["status"] != "observed":
        return None
    users: set[int] = set()
    inside = False
    for line in dump["text"].splitlines():
        if re.match(r"\s*Package \[", line):
            inside = line.strip().startswith(f"Package [{package}] ")
        match = re.match(r"\s+User ([0-9]{1,5}):.*\binstalled=true\b", line)
        if inside and match:
            users.add(int(match[1]))
    return sorted(users) or None


@operation("Checking the app to uninstall")
def uninstall_app(serial: str, package: str, *, yes: bool = False, expected_version_code: int | None = None) -> dict[str, Any]:
    dev.validate_package(package)
    validate_target(serial)
    if yes and expected_version_code is None:
        raise _refused("--yes also needs --expect-version-code with the version code the preview shows.")
    if expected_version_code is not None and (
        type(expected_version_code) is not int or not 0 <= expected_version_code <= 2**63 - 1
    ):
        raise _refused("Use a nonnegative 64-bit version code.")
    session = dev.Session(serial)
    before = dev._inspect(session, package)
    if before["installation"] == "not_installed":
        raise _refused("The app is not installed for the phone's current user.")
    version = before["metadata"]["version_code"]
    if before["installation"] != "installed" or version is None:
        raise _refused("The installed app and its version could not be read.")
    listing = session.query(["shell", "pm", "list", "packages", "-3", "--user", str(before["android_user"]), package])
    if listing["status"] != "observed" or f"package:{package}" not in listing["text"].split():
        raise _refused("The app is not confirmed to be user-installed; system apps are never removed.")
    if expected_version_code is not None and expected_version_code != version:
        raise _refused(f"The phone has version code {version}, not the approved {expected_version_code}.")
    users = _users_with_app(session, package)
    report = {"schema_version": 1, "serial": serial, "package": package, "version_code": version,
              "version_name": before["metadata"]["version_name"], "android_users": users, "erases": ERASES}
    if not yes:
        display_serial = serial if re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", serial) else "SERIAL"
        return {**report, "status": "preview", "exit_code": 0, "mutations": [],
                "to_approve": f"adapt app uninstall -s {display_serial} --package {package} --expect-version-code {version} --yes",
                "note": "Nothing was removed. --yes is the user's approval for this exact app, version and phone."}

    outcome = _run_uninstall(session, package, version)
    checked_users = sorted({before["android_user"], *(users or [])})
    installations = {user: dev.package_installation(session, package, user)[0] for user in checked_users}
    states = set(installations.values())
    if states == {"not_installed"} and outcome == "success":
        status, after, code = "uninstalled", "not_installed", 0
        mutations = ["uninstalled for all Android users"]
    elif "installed" in states:
        status, after, code = "uninstall_failed", "installed", 1
        mutations = [] if states == {"installed"} else ["uninstall sent; some users may be affected"]
    else:
        status, after, code = "uninstall_unverified", "unknown", 2
        mutations = ["uninstall sent; result unknown"]
    return {**report, "status": status, "exit_code": code, "adb_outcome": outcome, "installation_after": after,
            "installation_by_user": installations, "mutations": mutations,
            "claim_boundary": "Success requires Android to report removal and the app to be absent for every checked user."}


@dev.app_app.command("uninstall")
def uninstall_command(serial: str = typer.Option(..., "--serial", "-s"), package: str = typer.Option(..., "--package"),
                      expected_version_code: int | None = typer.Option(None, "--expect-version-code", help="Version code the preview showed; required with --yes."),
                      yes: bool = typer.Option(False, "--yes", help="The user approved erasing this app and its data."),
                      json_output: bool = typer.Option(False, "--json")):
    """Preview, then with --yes uninstall one user-installed app and erase its data for all users."""
    dev._emit(uninstall_app, json_output, serial=serial, package=package, yes=yes, expected_version_code=expected_version_code)
