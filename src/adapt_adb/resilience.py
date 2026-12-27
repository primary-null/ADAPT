"""`adapt app resilience`: does half-finished work survive leaving the app and coming back?

A flow leaves a half-finished screen. ADAPT presses HOME, returns to the same task and looks for the
text again. It does that twice: once as it is, and once after ending the app's process in the
background, as Android does when it needs memory. Android keeps the record of a screen while its
process is gone, so the same record in the same task shows a real return, and a new record a new start.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer

from adapt_adb import (
    cli_flow,
    dev_options,
    flow_matrix,
    memory_trend,
    rapid,
    safety,
    trace_flow,
    trial_run,
)
from adapt_adb import development as dev
from adapt_adb.app_evidence import _guard_and_run, clean_device_text
from adapt_adb.cli_flow import call_step_tool
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.progress import operation
from adapt_adb.render.ui_summary import capture_ui_summary
from adapt_adb.trial_run import EXIT_CODES, Phone, TrialError

WAIT_S = 10.0
LEAVE_S = 15.0  # Android can take 10 s to stop a screen after the next one is shown
POLL_S = 0.5
MAX_NODES = 500
MAIN, LAUNCHER = "android.intent.action.MAIN", "android.intent.category.LAUNCHER"
LAUNCH_FLAGS = "0x10200000"  # what a launcher sends: new task, and reset the task if needed
NO_CRASH = {"none_found", "unknown"}
NOTE = ("An app only has to bring back what people typed and where they were. Swiping an app away in recents is something else and "
        "was not tested. Turning the phone, low memory and other processes of your app were not tested either. Each check was run once.")
UNSEEN = ("ADAPT could not see your text on the screen where the flow ended. That does not mean your app is wrong: "
          "web pages and apps that draw their own text often do not describe it to Android.")


class ResilienceError(ValueError):
    """An option that was refused before the phone was used."""

    failure_id = "app.resilience_options_invalid"


# -- the app's activities ---------------------------------------------------


@dataclass(frozen=True)
class Activity:
    """One activity record of the app."""

    id: str
    name: str
    task: int
    state: str | None = None
    saved: bool | None = None  # whether Android holds the screen's saved state
    pid: int | None = None
    intent: str | None = None


@dataclass(frozen=True)
class Activities:
    """The app's records, top first. `in_front` is None while Android names no single resumed activity."""

    records: tuple[Activity, ...]
    in_front: bool | None
    front: Activity | None

    def find(self, record: str) -> Activity | None:
        return next((item for item in self.records if item.id == record), None)

    def root(self, task: int) -> Activity:
        return [item for item in self.records if item.task == task][-1]


_HIST = re.compile(r"( *)\* Hist +#\d+: ActivityRecord\{([0-9a-f]+) u(\d+) ([^\s/{}]+)/([^\s{}]+)\}? t(\d+)\b[^{}]*\}+ *")
_RESUMED = re.compile(r"(?m)^  ResumedActivity: ActivityRecord\{([0-9a-f]+) ")
_APP = re.compile(r"app=(?:null|ProcessRecord\{[0-9a-f]+ ([0-9]{1,10}):.*)")
_STATE = re.compile(r"state=([A-Z_]+)\b.*")
_SAVED = re.compile(r"mHaveState=(true|false)\b.*")
_INTENT = re.compile(r"Intent \{ (.*) \}")


def parse_activities(text: str, package: str, user: int) -> Activities:
    """The app's records from `dumpsys activity activities`. Other apps' records are not kept."""
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    depth = 0
    for line in text.splitlines():
        if head := _HIST.fullmatch(line):
            depth = len(head[1])
            current = None
            if head[4] == package and int(head[3]) == user and all(item["id"] != head[2] for item in records):
                current = {"id": head[2], "name": f"{head[4]}/{head[5]}", "task": int(head[6])}
                records.append(current)
        elif current is not None and line.strip():
            indent = len(line) - len(line.lstrip(" "))
            if indent <= depth:
                current = None
            elif indent == depth + 2:  # deeper lines and later repeats can quote the app's own text
                body = line.strip()
                if match := _APP.fullmatch(body):
                    current.setdefault("pid", int(match[1]) if match[1] else None)
                elif match := _STATE.fullmatch(body):
                    current.setdefault("state", match[1])
                elif match := _SAVED.fullmatch(body):
                    current.setdefault("saved", match[1] == "true")
                elif match := _INTENT.fullmatch(body):
                    current.setdefault("intent", match[1])
    found = tuple(Activity(**item) for item in records)
    resumed = set(_RESUMED.findall(text))
    if len(resumed) != 1:
        return Activities(found, None, None)
    front = next((item for item in found if item.id in resumed), None)
    return Activities(found, front is not None, front)


def return_command(root: Activity, package: str) -> list[str] | None:
    """The start that brings this task back unchanged, or None when neither its icon nor app_launch opened it.

    Android opens a second copy of the first screen when the action, category or package differ from the
    ones the task was started with, and app_launch sends none of them. So they are repeated exactly.
    """
    fields = dict(part.split("=", 1) for part in (root.intent or "").split() if "=" in part)
    if fields.keys() & {"dat", "typ", "id", "sel"}:
        return None
    component, limited = fields.get("cmp", ""), fields.get("pkg")
    if not safety.is_component_name(component) or component.split("/")[0] != package or limited not in {None, package}:
        return None
    started = fields.get("act"), fields.get("cat")
    if started == (MAIN, f"[{LAUNCHER}]"):
        how = ["-a", MAIN, "-c", LAUNCHER]
    elif started == (None, None) and limited is None:
        how = []
    else:
        return None
    return ["shell", "am", "start", *how, "-f", LAUNCH_FLAGS, "-n", component, *(["-p", package] if limited else [])]


def _query(phone: Phone, args: list[str]) -> dict[str, Any]:
    if safety.match_agent_shell_shape(args) is None:
        raise ResilienceError("ADAPT refused an unexpected phone command.")
    return _guard_and_run(phone.adb, phone.serial, args, runner=subprocess.run, timeout=20, preflight_checked=[True])


def _ask(phone: Phone, args: list[str]) -> str | None:
    result = _query(phone, args)
    return result["stdout"].replace("\r\n", "\n") if result["status"] == "observed" else None


def _activities(phone: Phone, package: str) -> Activities:
    text = _ask(phone, ["shell", "dumpsys", "activity", "activities"])
    return parse_activities(text or "", package, phone.identity.android_user)


def _start_time(phone: Phone, pid: int | None) -> int | None:
    text = _ask(phone, ["shell", "cat", f"/proc/{pid}/stat"]) if pid else None
    return memory_trend._start_identity(text, pid) if text and pid else None


def _pids(phone: Phone, package: str) -> set[int] | None:
    """The app's main processes, empty when there are none, or None when the phone did not say."""
    result = _query(phone, ["shell", "pidof", package])
    if result["status"] != "observed" and (result["returncode"] != 1 or result["stdout"].strip() or result["stderr"]):
        return None  # a missing process is exit code 1 without any text
    return {int(item) for item in result["stdout"].split() if item.isdigit()}


def _launcher_command(phone: Phone, package: str) -> list[str] | None:
    """What the app's icon sends."""
    component = cli_flow._agent_tools()._resolve_launcher(phone.adb, phone.serial, package)
    if not isinstance(component, str):
        return None
    return ["shell", "am", "start", "-a", MAIN, "-c", LAUNCHER, "-f", LAUNCH_FLAGS, "-n", component]


# -- the text on the screen -------------------------------------------------


@dataclass(frozen=True)
class Wanted:
    text: str
    resource_id: str | None = None

    def shown_by(self, node: dict[str, Any]) -> bool:
        return self.text in (node["text"], node["content_desc"]) and self.resource_id in (None, node["resource_id"])


def _wanted(text: str, resource_id: str | None) -> Wanted:
    text = text.strip()
    if not 0 < len(text) <= 200 or not text.isprintable():
        raise ResilienceError("--expect-text must be one line of 1 to 200 characters.")
    if resource_id is not None and not re.fullmatch(r"[A-Za-z0-9_.:/\-]{1,200}", resource_id):
        raise ResilienceError("--expect-id must look like com.example.app:id/title.")
    return Wanted(text, resource_id)


def read_text(phone: Phone, package: str, wanted: Wanted) -> str:
    """present, missing, covered (another app or a system window is in front) or unknown."""
    answers: list[Any] = []
    guarded = cli_flow._mcp_tools().guarded_runner(phone.adb)

    def keep(argv: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        result = guarded(argv, **options)
        answers.append(result.stdout)
        return result

    try:
        read = capture_ui_summary(phone.adb, phone.serial, max_nodes=MAX_NODES, runner=keep)
        nodes = read["nodes"]
        if "windows" in read:
            owners = {window["index"]: window["package"] for window in read["windows"]}
            active = next(window["package"] for window in read["windows"] if window["active"])
            nodes = [node for node in nodes if owners[node["window"]] == package]
        else:  # Android's own dump covers one window, and only the raw answer names its app
            xml = next(item for item in reversed(answers) if isinstance(item, str) and "<hierarchy" in item)
            top = ET.fromstring(xml[xml.index("<hierarchy"):xml.rindex("</hierarchy>") + len("</hierarchy>")]).find("node")
            active = None if top is None else top.get("package")
    except (RuntimeError, ValueError, OSError, LookupError, StopIteration, ET.ParseError, subprocess.SubprocessError):
        return "unknown"
    if not active:
        return "unknown"
    if active != package:
        return "covered"
    if any(wanted.shown_by(node) for node in nodes):
        return "present"
    return "unknown" if len(read["nodes"]) >= MAX_NODES else "missing"


def _until(read: Callable[[], Any], done: Callable[[Any], bool], seconds: float = WAIT_S) -> Any:
    """Read until `done`, for a limited time. Returns the last reading."""
    deadline = time.monotonic() + seconds
    while True:
        seen = read()
        if done(seen) or time.monotonic() + POLL_S >= deadline:
            return seen
        time.sleep(POLL_S)


# -- one check --------------------------------------------------------------


def judge(closed: bool, before: Activity, after: Activities, text: str, process: str) -> dict[str, Any]:
    """What the return proved. A missing signal never passes."""
    here, left = after.front, after.find(before.id)
    facts: dict[str, Any] = {"process": process, "text": text if text in {"present", "missing"} else "unknown"}

    def verdict(status: str, reason: str) -> dict[str, Any]:
        return {**facts, "status": status, "reason": reason}

    if here is None:
        return verdict("inconclusive", "Your app was not confirmed in front after the return.")
    first_screen = left is None and here == after.root(here.task)
    facts.update(task="same" if here.task == before.task else "new",
                 activity_record="same" if here.id == before.id else "new", first_screen=first_screen)
    if text == "covered":
        return verdict("inconclusive", "Another app or a system dialog was in front of your app after the return.")
    if first_screen and text == "missing" and all(item.task != before.task for item in after.records):
        return verdict("failed", "Your app started again from its first screen, and your text was gone.")
    if here.task != before.task:
        return verdict("inconclusive", "Your app started again from its first screen, in a new task." if first_screen else
                       "Android opened another task of your app than the one that was left.")
    if text == "unknown":
        return verdict("inconclusive", "The screen could not be read after the return.")
    if left is not None and here != left:
        return verdict("inconclusive", "Another screen of your app was on top of the one that was left.")
    if text == "missing":
        return verdict("failed", "Your app started again from its first screen, and your text was gone." if first_screen else
                       "Your text was gone.")
    if here.name != before.name:
        return verdict("inconclusive", "Your text was there, but on another screen than the one that was left.")
    if closed and left is None:
        return verdict("inconclusive", "Your text was there, but your app started the screen again instead of returning to it.")
    if closed and process != "new":
        return verdict("inconclusive", "Your text was there, but ADAPT could not confirm that your app came back in a new process.")
    return verdict("passed", "Your text was still there.")


def _close(phone: Phone, package: str, before: Activity) -> str | None:
    """End the app's background process as Android does. Returns None when it is proven gone, else why not.

    `am kill` ends only the named app, and only while Android finds it safe to end. It is not a force stop.
    """
    _ask(phone, ["shell", "am", "kill", "--user", str(phone.identity.android_user), package])

    def ended(seen: tuple[Activities, set[int] | None]) -> bool:
        found, pids = seen
        record = found.find(before.id)
        return found.in_front is False and (record is None or record.pid is None) and pids is not None and before.pid not in pids

    seen = _until(lambda: (_activities(phone, package), _pids(phone, package)), ended)
    if ended(seen):
        return None
    record = seen[0].find(before.id)
    if before.pid in (seen[1] or ()) or (record is not None and record.pid == before.pid):
        return "Android kept the app running, so this was not tested."
    return "ADAPT could not confirm that your app's process ended."


def _check(phone: Phone, package: str, steps: list[dict[str, Any]], wanted: Wanted, *, close: bool) -> dict[str, Any]:
    """Run the flow, leave with HOME, end the process if asked, return, and look again."""
    row: dict[str, Any] = {"process": "unknown", "task": "unknown", "activity_record": "unknown", "first_screen": None,
                           "text": "unknown", "crash": None, "flow": None}
    if close:
        row["closed"] = False
    mark: str | None = None
    left = False

    def stop(status: str, reason: str) -> dict[str, Any]:
        return {**row, "status": status, "reason": reason}

    def run() -> dict[str, Any]:
        nonlocal left, mark
        trace_flow.Phone(phone.serial, phone.adb).screen()
        mark = call_step_tool("log_mark", {"device": phone.serial}).get("mark")
        flow = rapid._run_once(phone.adb, phone.serial, package, steps)
        row["flow"] = {key: flow[key] for key in ("status", "steps_run", "steps_total", "duration_ms", "failed_step")}
        row["crash"] = flow["crash"]
        if flow["status"] == "crashed":
            return stop("failed" if close else "blocked", "Your app crashed or froze during the flow, before ADAPT left it.")
        if flow["status"] != "passed":
            return stop("blocked", f"The flow did not finish. {flow['reason'] or ''}".strip())
        seen = _until(lambda: read_text(phone, package, wanted), lambda text: text == "present")
        if seen != "present":
            return stop("blocked", {
                "missing": UNSEEN, "covered": "Another app or a system dialog was in front of your app where the flow ended.",
            }.get(seen, "The screen could not be read where the flow ended."))
        now = _until(lambda: _activities(phone, package), lambda found: found.front is not None)
        before = now.front
        if before is None or before.pid is None:
            return stop("blocked", "ADAPT could not tell which screen of your app was in front.")
        command = return_command(now.root(before.task), package) or _launcher_command(phone, package)
        if command is None:
            return stop("blocked", "Your app has no icon that ADAPT could open it with again.")
        started = _start_time(phone, before.pid)

        left = True
        if "error" in call_step_tool("key", {"device": phone.serial, "key": "HOME"}):
            return stop("inconclusive", "The phone did not accept the HOME key.")

        def stopped(found: Activities) -> bool:
            record = found.find(before.id)
            ready = record is None or (record.state in {"STOPPED", "DESTROYED"} and (record.saved is True or not close))
            return found.in_front is False and ready

        away = _until(lambda: _activities(phone, package), stopped, LEAVE_S)
        if away.in_front is not False:
            return stop("inconclusive", "ADAPT could not confirm that your app left the front after HOME.")
        if close:
            if not stopped(away):
                return stop("inconclusive", "Android had not saved the state of your app's screen, so ADAPT did not close your app.")
            problem = _close(phone, package, before)
            if problem:
                return stop("inconclusive", problem)
            row["closed"] = True

        _ask(phone, command)
        _until(lambda: _activities(phone, package), lambda found: found.front is not None and found.front.state == "RESUMED")
        text = _until(lambda: read_text(phone, package, wanted), lambda found: found == "present")
        after = _activities(phone, package)
        pid = after.front.pid if after.front else None
        process = "unknown"
        if pid is not None and pid != before.pid:
            process = "new"
        elif pid is not None and started is not None and (again := _start_time(phone, pid)) is not None:
            process = "same" if again == started else "new"  # Android can give an old ID to a new process
        return {**row, **judge(close, before, after, text, process)}

    try:
        result = run()
    except (ValueError, UnsafeAdbServerError, safety.AdaptError) as exc:
        result = stop("inconclusive" if left else "blocked", clean_device_text(str(exc), 300))
    if left:
        result["crash"] = rapid._new_crash(phone.adb, phone.serial, package, mark)
        if result["crash"]["kind"] not in NO_CRASH:
            result.update(status="failed", reason=f"Your app crashed or froze ({result['crash']['kind']}).")
    return result


# -- the command ------------------------------------------------------------


def _checked(serial: str, package: str, flow: Path, text: str, resource_id: str | None) -> tuple[Wanted, str, list[dict[str, Any]]]:
    """Everything that can be checked without the phone."""
    validate_target(serial)
    dev.validate_package(package)
    wanted = _wanted(text, resource_id)
    name, steps = rapid._load_journey(flow, package, serial)
    return wanted, name, steps


def resilience_preview(serial: str, package: str, flow: Path, text: str, resource_id: str | None) -> dict[str, Any]:
    """What `--yes` would do. Never contacts the phone."""
    wanted, name, steps = _checked(serial, package, flow, text, resource_id)
    return {"schema_version": 1, "status": "preview", "exit_code": 0, "serial": serial, "package": package, "flow": name,
            "expect_text": wanted.text, "expect_id": wanted.resource_id, "device_access": False,
            "steps": [step.get("label") or step["tool"] for step in steps],
            "note": "Nothing was run and the phone was not contacted. Add --yes to run it."}


@operation("Checking whether half-finished work survives")
def resilience_run(serial: str, package: str, flow: Path, text: str, resource_id: str | None) -> dict[str, Any]:
    """Leave the app and return, once as it is and once after ending its process in the background.

    Raises before the flow runs when the phone, app, flow or an option is not usable.
    """
    wanted, name, steps = _checked(serial, package, flow, text, resource_id)
    adb = dev_options._resolve_adb_path(None)
    phone = Phone(adb, serial, dev_options._read_identity(adb, serial))
    checks: list[dict[str, Any]] = [{"check": "home_and_back", "status": "not_run"}, {"check": "closed_in_background", "status": "not_run"}]
    gaps: list[str] = []
    cancelled = False
    with trial_run.reserve(phone.identity, client="adapt app resilience"):
        pending = trial_run.pending_changes(phone.identity, Path.cwd())
        if pending:
            raise tagged(TrialError("An earlier ADAPT change on this phone was not put back. Restore it first: "
                                    + trial_run.recovery_command(serial, pending[0])), "devopts.snapshot_pending")
        app = rapid._read_app(serial, package, phone.identity.android_user)
        still_same = flow_matrix._still_same(phone, package, app, rapid._boot_count(adb, serial), None)
        try:
            for check in checks:
                check["status"] = "not_finished"
                check.update(_check(phone, package, steps, wanted, close=check is checks[1]))
                moved = still_same()
                if moved is not None:
                    gaps.append(moved)
                if (check["crash"] or {}).get("kind") == "unknown":
                    gaps.append("ADAPT could not read whether your app crashed.")
                if gaps or check["status"] != "passed":
                    break
        except KeyboardInterrupt:
            cancelled = True
    status, reason = ("cancelled", "You stopped the check. No setting was changed.") if cancelled else _result(checks, gaps)
    return {"schema_version": 1, "status": status, "exit_code": EXIT_CODES[status], "reason": reason,
            "failure_id": f"app.resilience_{status}" if status in {"blocked", "failed", "inconclusive"} else None,
            "serial": serial, "package": package, "version_code": app[1], "android_user": phone.identity.android_user, "flow": name,
            "checks": checks, "gaps": gaps, "note": NOTE}


def _result(checks: list[dict[str, Any]], gaps: list[str]) -> tuple[str, str]:
    first, second = checks
    if first["status"] != "passed":
        return first["status"], f"{first['reason']} The second check was not run."
    if second["status"] == "failed":
        return "failed", f"Leaving and returning was fine. After Android closed the app: {second['reason']}"
    if second["status"] == "not_run":
        return "inconclusive", "Your text was still there after the first return, but the first check has a gap, so the second one was not run."
    if second["status"] != "passed":
        return "inconclusive", second["reason"]
    if gaps:
        return "inconclusive", "Your text was still there both times, but the check has a gap."
    return "passed", "Your text was still there after you left your app, and after Android closed it in the background."


def _describe(check: dict[str, Any]) -> list[str]:
    home = check["check"] == "home_and_back"
    title = "Home and back" if home else "Closed in the background"
    if check["status"] in {"not_run", "not_finished"}:
        return [f"{title}: {check['status'].replace('_', ' ')}."]
    status = check["status"].capitalize()
    if check["task"] == "unknown":
        return [f"{title}: {status}. {check['reason']}"]
    process = {"same": "same process", "new": "new process"}.get(check["process"], "process not known")
    task = "same task" if check["task"] == "same" else "another task"
    text = {"present": "still there", "missing": "missing"}.get(check["text"], "not known")
    lines = [f"{title}: {'' if home else 'yes, '}{process}, {task}. Your text: {text}. {status}."]
    if home and check["process"] == "new":
        lines.append("  Your app's process ended by itself while your app was in the background.")
    return lines if check["status"] == "passed" else [*lines, f"  {check['reason']}"]


def _render(report: dict[str, Any]) -> str:
    if report["status"] == "preview":
        element = f" in {report['expect_id']}" if report["expect_id"] else ""
        return "\n".join([
            "ADAPT / APP RESILIENCE / PREVIEW", f"App: {report['package']}", f"Flow: {report['flow']}",
            "1. Run the flow: " + ", ".join(report["steps"]),
            f"2. Look for \"{report['expect_text']}\"{element}, press HOME, return to your app and look again",
            "3. Run the flow again, press HOME and end your app's process in the background, as Android does when it needs memory",
            "4. Return to your app and look again", "No setting is changed and no app data is cleared.", report["note"]])
    lines = ["ADAPT / APP RESILIENCE", f"App: {report['package']}, version code {report['version_code']}", f"Flow: {report['flow']}"]
    for check in report["checks"]:
        lines += _describe(check)
    lines += [f"Gap: {item}" for item in report["gaps"]]
    return "\n".join([*lines, f"Result: {report['status']}. {report['reason']}", report["note"]])


@dev.app_app.command("resilience")
def resilience_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your app's exact application ID. The flow must name the same one."),
    flow: Path = typer.Option(..., "--flow", help="The flow file that leaves a half-finished screen, such as a draft."),
    expect_text: str = typer.Option(..., "--expect-text", help="The whole text of one element that must still be there."),
    expect_id: str | None = typer.Option(None, "--expect-id", help="Resource ID of the element that must show the text."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Run it on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Check whether half-finished work survives leaving your app, and Android closing it in the background."""
    try:
        report = (resilience_run if yes else resilience_preview)(serial, package, flow, expect_text, expect_id)
        failure_id = report.pop("failure_id", None)
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        failure_id = classify(exc, area="dev_options")
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), 2000)}
    context = FailureContext.from_runtime(command="app resilience")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        if report["status"] == "refused":
            typer.echo(f"Error: {report['error']}", err=True)
        else:
            typer.echo(_render(report))
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
