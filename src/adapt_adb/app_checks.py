"""`adapt app memory-limit` and `adapt app links`: two read-only questions about an installed app.

How much memory does Android allow it before closing it, and do its web links open in it? Both
only read; neither changes a limit, a link choice or a verification result.

Memory limiter: https://source.android.com/docs/core/perf/memory-limiter
App links: https://developer.android.com/training/app-links/verify-applinks
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.app_evidence import (
    AppEvidenceError,
    clean_device_text,
    parse_exit_info_records,
)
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

FIRST_LIMITER_API = 37
FIRST_LINKS_API = 31
MAX_DOMAINS = 500
MAX_LISTED = 40

_LIMIT_ROW = re.compile(r"(?m)^\s*(visible|not-visible):\s+(.*)$")
_LIMIT_VALUE = re.compile(r"\b(memHigh|memMax|swapMax)=([0-9]{1,9})MB\b")
_LIMIT_NAMES = {"memHigh": "slowed_above_mb", "memMax": "closed_above_mb", "swapMax": "swap_max_mb"}
_BUDGET = re.compile(r"(?m)^\s*Memory Budget\s*$")
_BUDGET_ROWS = {"Current Usage": "used_kb", "Peak Usage": "peak_kb", "Limit": "limit_kb"}

# What each documented verification state means, and whether Android treats the domain as the app's own.
LINK_STATES: dict[str, tuple[bool, str]] = {
    "verified": (True, "the website confirms this app"),
    "approved": (True, "approved by a command on this phone, not by the website"),
    "system_configured": (True, "approved by the phone's own configuration"),
    "migrated": (True, "kept from an older check"),
    "restored": (True, "approved after a data restore"),
    "none": (False, "not checked yet; Android checks after installation and needs the internet"),
    "denied": (False, "refused by a command on this phone"),
    "legacy_failure": (False, "refused by an older check, which gives no reason"),
}
_DOMAIN = re.compile(r"(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _open(serial: str, package: str) -> tuple[dev.Session, dict[str, Any], int]:
    """The session, the installed app and the phone's API level; raises when any of them is not known."""
    dev.validate_package(package)
    validate_target(serial)
    session = dev.Session(serial)
    user = _read(session, ["shell", "am", "get-current-user"], "The current Android user could not be read.")
    if not re.fullmatch(r"[0-9]{1,5}", user):
        raise tagged(dev.DevelopmentError("The current Android user could not be read."), "app.user_unobserved")
    installation, uid, status = dev.package_installation(session, package, int(user))
    if installation == "not_installed":
        raise tagged(dev.DevelopmentError(f"{package} is not installed for the current user."), "app.validation_failed")
    if installation != "installed":
        raise tagged(dev.DevelopmentError("ADAPT could not tell whether the app is installed."),
                     query_failure_id(status, "device.command_failed"))
    api = _read(session, ["shell", "getprop", "ro.build.version.sdk"], "The phone's Android version could not be read.")
    if not re.fullmatch(r"[0-9]{1,3}", api):
        raise tagged(dev.DevelopmentError("The phone's Android version could not be read."), "device.command_failed")
    return session, {"serial": serial, "package": package, "android_user": int(user), "uid": uid}, int(api)


def _read(session: dev.Session, args: list[str], problem: str) -> str:
    result = session.query(args)
    if result["status"] != "observed":
        raise tagged(dev.DevelopmentError(problem), query_failure_id(result["status"], "device.command_failed"))
    return result["text"]


# --- memory limit ---------------------------------------------------------------------------------

def parse_limiter_status(text: str) -> dict[str, Any]:
    """`am memory-limiter status`; a value that is not printed as expected stays None."""
    limits: dict[str, dict[str, int]] = {}
    for name, rest in _LIMIT_ROW.findall(text):
        values = {_LIMIT_NAMES[key]: int(value) for key, value in _LIMIT_VALUE.findall(rest)}
        if "closed_above_mb" in values:
            limits["on_screen" if name == "visible" else "in_background"] = values
    killing = re.search(r"\bkilling=(true|false)\b", text)
    limiting = re.search(r"\blimits=(true|false)\b", text)
    ignored = re.search(r"\bignored=(\S+)", text)
    enforced = None
    if killing and limiting:
        enforced = bool(re.search(r"(?m)^\s*enabled\b", text)) and killing[1] == limiting[1] == "true"
    return {"enforced": enforced, "limits": limits, "ignored": ignored[1] if ignored else None}


def _is_exempt(ignored: str | None, uid: int | None) -> bool | None:
    if ignored in {"none", "all"}:
        return ignored == "all"
    numbers = re.findall(r"[0-9]+", ignored or "")
    return str(uid) in numbers if numbers and uid is not None else None


def parse_budget(text: str) -> dict[str, int | None] | None:
    """The app's own column of `Memory Budget` in `dumpsys meminfo`, added up over all its processes."""
    found = _BUDGET.search(text)
    if found is None:
        return None
    result: dict[str, int | None] = dict.fromkeys(_BUDGET_ROWS.values())
    for line in text[found.end():].splitlines():
        if line.strip().startswith("Usage Breakdown"):
            break
        label, _, rest = line.strip().partition(":")
        words = rest.split()
        if label in _BUDGET_ROWS and len(words) == 2 and re.fullmatch(r"[0-9]{1,12}", words[1]):
            result[_BUDGET_ROWS[label]] = int(words[1])
    return result


def _limit_closure(session: dev.Session, package: str) -> dict[str, Any]:
    result = session.query(["shell", "dumpsys", "activity", "exit-info", package])
    if result["status"] != "observed":
        return {"status": "unknown"}
    try:
        _, last = parse_exit_info_records(result["text"], package)
    except AppEvidenceError:
        return {"status": "unknown"}
    if last is None:
        return {"status": "no_record"}
    return {"status": "over_memory_limit" if last["memory_limited"] else "other_reason", "at": last["at"], "reason": last["reason"]}


@operation("Reading the app's memory limit")
def memory_limit(serial: str, package: str) -> dict[str, Any]:
    """What Android's memory limiter allows this app, and how much it uses now."""
    session, app, api = _open(serial, package)
    report = {"schema_version": 1, **app, "api_level": api, "limits": {}, "exempt": None, "running": None,
              "usage": None, "last_exit": None, "mutations": [],
              "note": "Above the first value Android slows the app down; above the second it closes it. Limits differ between "
                      "phones, so a small app here can still be too big for a phone with less memory."}
    if api < FIRST_LIMITER_API:
        return {**report, "status": "not_available", "exit_code": 0,
                "summary": "This phone has no per-app memory limit: Android added it in Android 17."}
    limiter = session.query(["shell", "am", "memory-limiter", "status"])
    if limiter["status"] != "observed":
        raise tagged(dev.DevelopmentError("Android's memory limiter did not answer."),
                     query_failure_id(limiter["status"], "device.command_failed"))
    state = parse_limiter_status(limiter["text"])
    meminfo = session.query(["shell", "dumpsys", "meminfo", package])
    text = meminfo["text"] if meminfo["status"] == "observed" else ""
    if "No process found for" in text:
        report["running"] = False
    elif "MEMINFO in pid" in text:
        report["running"] = True
        report["usage"] = parse_budget(text)
    report.update(limits=state["limits"], exempt=_is_exempt(state["ignored"], app["uid"]),
                  last_exit=_limit_closure(session, package))
    if state["enforced"] is None or (state["enforced"] and not state["limits"]):
        return {**report, "status": "unknown", "exit_code": 2, "summary": "ADAPT could not read this phone's memory limits."}
    if not state["enforced"]:
        return {**report, "status": "not_enforced", "exit_code": 0, "summary": "This phone does not enforce memory limits."}
    if report["exempt"]:
        return {**report, "status": "exempt", "exit_code": 0,
                "summary": "This phone enforces memory limits, but this app is exempt from them."}
    return {**report, "status": "limited", "exit_code": 0, "summary": _limit_summary(report)}


def _limit_summary(report: dict[str, Any]) -> str:
    parts = [f"{limit['closed_above_mb']} MB {where}" for key, where in (("on_screen", "while it is on screen"),
             ("in_background", "in the background")) if (limit := report["limits"].get(key))]
    text = f"Android closes this app above {' and '.join(parts)}."
    usage = report["usage"] or {}
    if usage.get("used_kb") is not None:
        text += f" It uses {usage['used_kb'] // 1024} MB now"
        text += f", {usage['peak_kb'] // 1024} MB at its highest." if usage.get("peak_kb") is not None else "."
    elif report["running"] is False:
        text += " It is not running, so there is no use to show."
    return text


def render_memory(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    for key, where in (("on_screen", "On screen"), ("in_background", "In the background")):
        limit = report["limits"].get(key)
        if limit and report["status"] == "limited":
            slowed = f"slowed above {limit['slowed_above_mb']} MB, " if "slowed_above_mb" in limit else ""
            lines.append(f"{where}: {slowed}closed above {limit['closed_above_mb']} MB")
    last = report["last_exit"] or {}
    if last.get("status") == "over_memory_limit":
        lines.append(f"Android closed this app for going over its limit at {last['at']} (the phone's time).")
    if report["status"] == "limited":
        lines.append(report["note"])
    return lines


# --- app links ------------------------------------------------------------------------------------

def parse_app_links(text: str, package: str) -> dict[str, Any] | None:
    """`pm get-app-links --user cur PACKAGE`; None when the output has no block for this app."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == f"{package}:"), None)
    if start is None:
        return None
    states: dict[str, str] = {}
    chosen: dict[str, bool] = {}
    allowed: bool | None = None
    section = None
    for line in lines[start + 1:]:
        word = line.strip()
        if word in {"Domain verification state:", "Enabled:", "Disabled:"}:
            section = word
        elif match := re.fullmatch(r"Verification link handling allowed: (true|false)", word):
            allowed, section = match[1] == "true", None
        elif section == "Domain verification state:":
            domain, _, state = word.rpartition(": ")
            if _DOMAIN.fullmatch(domain) and re.fullmatch(r"[a-z_]{1,32}|[0-9]{1,10}", state):
                states[domain] = state
        elif section and _DOMAIN.fullmatch(word):
            chosen[word] = section == "Enabled:"
    return {"states": states, "chosen": chosen, "allowed": allowed}


def _domain(name: str, state: str, chosen: bool | None, allowed: bool | None) -> dict[str, Any]:
    if state.isdigit():
        known: tuple[bool, str] | None = (False, (f"the check failed with code {state}; often the website's assetlinks.json "
                                                  "file is missing, wrong or not reachable"))
    else:
        known = LINK_STATES.get(state)
    opens: bool | None
    if allowed is False:
        opens, why = False, "links for this app are switched off in the phone's settings"
    elif chosen:
        opens, why = True, "switched on by the user in the phone's settings"
    elif known is None:
        opens, why = None, "ADAPT does not know this state"
    else:
        opens, why = known if allowed or not known[0] else (None, known[1])
    return {"domain": name, "state": state, "chosen_by_user": bool(chosen), "opens_in_app": opens, "why": why}


@operation("Checking the app's web links")
def app_links(serial: str, package: str) -> dict[str, Any]:
    """For each web domain the app claims: does a link to it open in the app, and why."""
    session, app, api = _open(serial, package)
    report = {"schema_version": 1, **app, "api_level": api, "link_handling_allowed": None, "domains": [],
              "truncated": False, "mutations": [],
              "note": "This is what the phone recorded; ADAPT opened no link and did not contact the websites. A link can still "
                      "open elsewhere if the app does not handle that page, or if the browser or another app keeps it."}
    if api < FIRST_LINKS_API:
        return {**report, "status": "not_available", "exit_code": 0,
                "summary": "This phone cannot report link checks: that needs Android 12 or newer."}
    text = _read(session, ["shell", "pm", "get-app-links", "--user", "cur", package], "The app's link checks could not be read.")
    found = parse_app_links(text, package)
    if found is None:
        if text.strip():
            return {**report, "status": "unknown", "exit_code": 2, "summary": "ADAPT could not read the phone's answer."}
        found = {"states": {}, "chosen": {}, "allowed": None}
    names = sorted({*found["states"], *found["chosen"]})
    rows = [_domain(name, found["states"].get(name, "none"), found["chosen"].get(name), found["allowed"]) for name in names]
    report.update(link_handling_allowed=found["allowed"], domains=rows[:MAX_DOMAINS], truncated=len(rows) > MAX_DOMAINS)
    if not rows:
        return {**report, "status": "no_links", "exit_code": 0, "summary": "This app claims no web links that Android checks."}
    closed = [row for row in rows if row["opens_in_app"] is False]
    unknown = [row for row in rows if row["opens_in_app"] is None]
    if closed:
        summary = f"Links to {len(closed)} of {len(rows)} domains do not open in this app."
        return {**report, "status": "some_open_elsewhere", "exit_code": 1, "summary": summary}
    if unknown:
        return {**report, "status": "unknown", "exit_code": 2,
                "summary": f"ADAPT could not tell for {len(unknown)} of {len(rows)} domains."}
    return {**report, "status": "all_open_in_app", "exit_code": 0, "summary": f"Links to all {len(rows)} domains open in this app."}


def render_links(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    # The ones that need attention first; a long list of working domains says little.
    rows = sorted(report["domains"], key=lambda row: (row["opens_in_app"] is True, row["domain"]))
    for row in rows[:MAX_LISTED]:
        answer = {True: "opens in the app", False: "does not open in the app", None: "unknown"}[row["opens_in_app"]]
        lines.append(f"  {row['domain']}  {answer}: {row['why']}")
    if len(rows) > MAX_LISTED:
        lines.append(f"  ... and {len(rows) - MAX_LISTED} more. --json lists them.")
    if rows:
        lines.append(report["note"])
    return lines


# --- commands -------------------------------------------------------------------------------------

def _emit(check: Callable[[str, str], dict[str, Any]], render: Callable[[dict[str, Any]], list[str]],
          serial: str, package: str, json_output: bool, problem_ids: dict[str, str]) -> None:
    try:
        report = check(serial, package)
    except ValueError as exc:
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc))}
        failure_id: str | None = classify(exc)
    else:
        failure_id = problem_ids.get(report["status"])
    context = FailureContext.from_runtime(command=current_command())
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in [report["error"]] if "error" in report else render(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])


_SERIAL = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`.")
_PACKAGE = typer.Option(..., "--package", help="Exact Android application ID, for example com.example.app.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@dev.app_app.command("memory-limit")
def memory_limit_command(serial: str = _SERIAL, package: str = _PACKAGE, json_output: bool = _JSON) -> None:
    """See how much memory Android allows an app before closing it, and how much it uses now."""
    _emit(memory_limit, render_memory, serial, package, json_output, {"unknown": "device.command_failed"})


@dev.app_app.command("links")
def links_command(serial: str = _SERIAL, package: str = _PACKAGE, json_output: bool = _JSON) -> None:
    """Check whether links to an app's websites open in the app or in the browser, and why."""
    _emit(app_links, render_links, serial, package, json_output,
          {"unknown": "device.command_failed", "some_open_elsewhere": "app.links_not_verified"})
