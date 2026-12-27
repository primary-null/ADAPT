"""Read Shizuku's installation and server process without starting it.

Shizuku setup and restart instructions: https://shizuku.rikka.app/guide/setup/
"""

from __future__ import annotations

import json
import re
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import detect_app, validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
)
from adapt_adb.progress import operation

PACKAGE = "moe.shizuku.privileged.api"
ISSUE = "https://github.com/RikkaApps/Shizuku/issues/2869"
NOTE = "ADAPT itself does not need Shizuku."
_START = ("Open the Shizuku app and start it over wireless debugging or from your computer. "
          "ADAPT does not start it. On a phone without root, start Shizuku again after each restart.")


def _read(session: dev.Session, *args: str) -> str | None:
    result = session.query(["shell", *args])
    return result["text"] if result["status"] == "observed" else None


def _number(text: str | None, digits: int) -> int | None:
    return int(text) if text and re.fullmatch(r"[0-9]{1," + str(digits) + r"}", text) else None


def parse_server(text: str | None) -> tuple[bool | None, str | None]:
    """Only an exact process name and a recognized owner identify the server."""
    lines = (text or "").splitlines()
    if len(lines) < 2 or lines[0].split() != ["USER", "NAME"]:
        return None, None
    owners = set()
    for line in lines[1:]:
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            return None, None
        owner, name = fields
        if name == "shizuku_server":
            owners.add(owner)
    if not owners:
        return False, None
    if owners == {"shell"} or owners == {"root"}:
        return True, owners.pop()
    return None, None


def _package_metadata(text: str) -> dict[str, Any]:
    # AOSP can indent direct fields one space past the package header. Match the shared parser's layout.
    header = re.search(r"(?m)^( *)Package \[" + re.escape(PACKAGE) + r"\] \([^\n)]*\):[ \t]*$", text)
    if header:
        indent = len(header[1])
        children = text[header.end():].splitlines(keepends=True)
        first = next((line for line in children if line.strip()), "")
        if len(first) - len(first.lstrip(" ")) == indent + 1:
            for index, line in enumerate(children):
                if line.strip():
                    if len(line) - len(line.lstrip(" ")) <= indent:
                        break
                    children[index] = " " + line
            text = text[:header.end()] + "".join(children)
    return dev.parse_package_dump(text, PACKAGE)


def _report(status: str, code: int, summary: str, **details: Any) -> dict[str, Any]:
    return {"schema_version": 1, "status": status, "exit_code": code, "summary": summary,
            "mutations": [], "note": NOTE, **details}


@operation("Checking Shizuku")
def detect_shizuku(serial: str) -> dict[str, Any]:
    validate_target(serial)
    session = dev.Session(serial)
    user = _number(_read(session, "am", "get-current-user"), 5)
    installed = None
    version_name = version_code = None
    if user is not None:
        installation, _, _ = dev.package_installation(session, PACKAGE, user)
        installed = {"installed": True, "not_installed": False}.get(installation)
        if installed:
            dump = _read(session, "dumpsys", "package", PACKAGE)
            metadata = _package_metadata(dump or "")
            version_name = clean_device_text(metadata["version_name"]) or None
            version_code = metadata["version_code"]

    api = _number(_read(session, "getprop", "ro.build.version.sdk"), 3) or None
    release = _read(session, "getprop", "ro.build.version.release")
    android_version = clean_device_text(release) if release and re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", release) else None
    running, owner = parse_server(_read(session, "ps", "-A", "-o", "USER,NAME"))
    details = {"package": PACKAGE, "android_user": user, "installed": installed, "version_name": version_name,
               "version_code": version_code, "running": running, "server_user": owner,
               "android_version": android_version, "api_level": api, "advice": []}
    if installed and running is False:
        details["advice"].append(_START)
    version = re.fullmatch(r"([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})(?:[.-][A-Za-z0-9.-]+)?", version_name or "")
    if api is not None and api >= 37 and version and tuple(map(int, version.groups())) <= (13, 6, 0):
        details["advice"].append("Shizuku 13.6.0 and older have reported problems on Android 17.")
        details["compatibility_source"] = ISSUE

    if (None in (installed, running, api, android_version)
            or (installed and None in (version_name, version_code))):
        return _report("unknown", 2, "ADAPT could not read all the information about Shizuku.", **details)
    if not installed:
        summary = "Shizuku is not installed for the current Android user."
        if running:
            summary += f" The phone reports a Shizuku server running as {owner}."
        return _report("not_installed", 0, summary, **details)
    if running:
        return _report("running", 0, f"The Shizuku server is running as {owner}.", **details)
    return _report("stopped", 0, "Shizuku is installed and its server is stopped.", **details)


def _render(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    if report.get("android_version") is not None:
        api = report.get("api_level")
        lines.append(f"Android {report['android_version']}" + (f" (API {api})." if api else "."))
    if report.get("version_name") is not None:
        code = report["version_code"]
        lines.append(f"Shizuku {report['version_name']}" + (f" (version code {code})." if code is not None else "."))
    lines.extend(report.get("advice", []))
    if report.get("compatibility_source"):
        lines.append(report["compatibility_source"])
    lines.append(report["note"])
    return lines


_SERIAL = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@detect_app.command("shizuku")
def shizuku_command(serial: str = _SERIAL, json_output: bool = _JSON) -> None:
    """Check whether Shizuku is installed and whether its server is running."""
    try:
        report = detect_shizuku(serial)
    except ValueError as exc:
        report = _report("unknown", 2, clean_device_text(str(exc)))
        failure_id = classify(exc)
    except KeyboardInterrupt:
        report = _report("unknown", 130, "The check was cancelled.")
        failure_id = None
    else:
        failure_id = "device.command_failed" if report["status"] == "unknown" else None
    context = FailureContext.from_runtime(command=current_command())
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in _render(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
