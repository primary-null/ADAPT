"""`adapt logs bug-report` and `adapt logs bug-summary`: what happened on a phone, from one bug report.

An Android bug report is a large archive full of private data. It stays in one file on your computer;
the summary keeps only restarts, crashes, freezes, closed apps and battery use, with app names and times.

https://developer.android.com/studio/debug/bug-report
https://source.android.com/docs/core/tests/debug/read-bug-reports
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.adb import resolve_adb
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.progress import operation
from adapt_adb.safety import validate_adb_args

CAPTURE_SECONDS = 900
MAX_TEXT = 2 * 1024 ** 3
MAX_LINE = 4096
MAX_ROWS = 40
MAX_SHOWN = 15
MAX_BATTERY = 10
PRIVATE = ("The bug report itself holds private data: names, places, accounts, messages in logs. Share it only with someone you trust. "
           "This summary holds app names and times only.")

# Reasons in `ApplicationExitInfo` that a person would notice. The rest is Android's normal housekeeping.
EXIT_KINDS = {4: "crash", 5: "native_crash", 6: "freeze", 7: "failed_to_start", 9: "used_too_much", 17: "over_memory_limit",
              18: "over_memory_limit"}
DROPBOX_KINDS = {"system_server_crash": "system_crash", "system_server_native_crash": "system_crash", "system_server_anr": "system_freeze",
                 "system_server_watchdog": "system_freeze", "SYSTEM_RESTART": "system_restart"}
KIND_TEXT = {"crash": "crashed", "native_crash": "crashed in native code", "freeze": "froze", "failed_to_start": "failed to start",
             "used_too_much": "was closed for using too much", "over_memory_limit": "was closed for going over its memory limit",
             "system_crash": "Android itself crashed", "system_freeze": "Android itself froze", "system_restart": "Android restarted itself"}
BOOT_TEXT = (("shutdown,battery", "the battery was empty", True), ("shutdown,thermal", "the phone was too hot", True),
             ("reboot,ota", "a system update", False), ("shutdown,userrequested", "switched off by someone", False),
             ("reboot,userrequested", "restarted by someone", False), ("reboot,adb", "restarted from a computer", False),
             ("reboot,shell", "restarted from a computer", False), ("reboot,longkey", "the power button was held down", False),
             ("kernel_panic", "the system's core crashed", True), ("watchdog", "the system stopped answering", True),
             ("reboot,rescueparty", "Android tried to repair itself after repeated crashes", True))

_STAMP = r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2})"
_EXIT_STAMP = re.compile(rf"timestamp={_STAMP}")
_EXIT_REASON = re.compile(r"process=([A-Za-z0-9_.:$-]{1,200}) reason=([0-9]{1,3}) ")
_DROPBOX = re.compile(rf"{_STAMP} ([A-Za-z_]{{1,64}}) \(")
_BOOT = re.compile(r"([a-z0-9_,.\- ]{1,120}?),([0-9]{9,11})\]?")
_UID = re.compile(r"  {0,4}UID (u([0-9]{1,3})a([0-9]{1,5})|[0-9]{1,8}): ([0-9.]{1,12})\b")
_PACKAGE = re.compile(r"  Package \[([A-Za-z0-9_.]{1,255})\] ")


class BugReportError(dev.DevelopmentError):
    failure_id = "logs.bug_report_unreadable"


def _lines(archive: zipfile.ZipFile, name: str) -> Iterator[str]:
    """Lines cut at MAX_LINE; the end of a longer line is skipped, not returned as a new one."""
    with archive.open(name) as raw, io.TextIOWrapper(raw, "utf-8", "replace", newline="\n") as text:
        fresh = True
        while line := text.readline(MAX_LINE):
            if fresh:
                yield line.rstrip("\r\n")
            fresh = line.endswith("\n")


def _main_entry(archive: zipfile.ZipFile) -> str:
    names = archive.namelist()
    name = None
    if "main_entry.txt" in names:
        with archive.open("main_entry.txt") as handle:
            name = handle.read(512).decode("utf-8", "replace").strip()
    if name not in names:
        found = [item for item in names if re.fullmatch(r"bugreport-[^/]{1,200}\.txt", item)]
        name = found[0] if len(found) == 1 else None
    if name is None:
        raise BugReportError("This archive is not an Android bug report.")
    if archive.getinfo(name).file_size > MAX_TEXT:
        raise BugReportError("This bug report is too large to read.")
    return name


def _boots(entries: list[str]) -> list[dict[str, Any]]:
    """Newest first: the reasons Android recorded for its last starts."""
    rows = []
    for entry in entries:
        match = _BOOT.fullmatch(entry.strip().lstrip("["))
        if match is None:
            continue
        reason, when = match[1].strip(", "), datetime.fromtimestamp(int(match[2]), UTC)
        meaning, unexpected = next(((text, bad) for key, text, bad in BOOT_TEXT if key in reason), (None, None))
        # A phone whose clock was not set yet records a time in the distant past.
        rows.append({"reason": reason, "meaning": meaning, "unexpected": unexpected,
                     "at_utc": when.strftime("%Y-%m-%d %H:%M:%S") if when.year >= 2024 else None})
    return rows


def _event(events: dict[tuple[str, str | None], dict[str, Any]], kind: str, process: str | None, when: str) -> None:
    row = events.setdefault((kind, process), {"kind": kind, "app": process, "count": 0, "first": when, "last": when})
    row["count"] += 1
    row["first"], row["last"] = min(row["first"], when), max(row["last"], when)


def _tombstones(archive: zipfile.ZipFile, events: dict[tuple[str, str | None], dict[str, Any]]) -> None:
    """Native crashes Android still has files for. They reach further back than its list of closed apps."""
    found: dict[tuple[str, str | None], dict[str, Any]] = {}
    for name in [item for item in archive.namelist() if re.fullmatch(r"FS/data/tombstones/tombstone_[0-9]{2}", item)][:100]:
        with archive.open(name) as handle:
            head = handle.read(4096).decode("utf-8", "replace")
        when, process = re.search(rf"(?m)^Timestamp: {_STAMP}", head), re.search(r"(?m)^Cmdline: ([A-Za-z0-9_.:/$@-]{1,200})", head)
        if when:
            _event(found, "native_crash", process[1] if process else None, when[1])
    for key, row in found.items():
        if key not in events or events[key]["count"] < row["count"]:
            events[key] = row


def summarise(path: Path) -> dict[str, Any]:
    """Read one bug report archive on this computer. Nothing is unpacked to disk."""
    try:
        with zipfile.ZipFile(path) as archive:
            return _summarise(archive, path)
    except (OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
        raise BugReportError("The file could not be read as a bug report archive.") from exc


def _summarise(archive: zipfile.ZipFile, path: Path) -> dict[str, Any]:
    events: dict[tuple[str, str | None], dict[str, Any]] = {}
    facts: dict[str, str | None] = dict.fromkeys(("captured", "build", "android_sdk", "uptime"))
    battery: dict[str, Any] = {"time_on_battery": None, "discharge_mah": None, "capacity_mah": None}
    use: dict[str, float] = {}
    names: dict[str, list[str]] = {}
    boots: list[str] = []
    section = package = when = None
    in_boots = False
    for number, line in enumerate(_lines(archive, _main_entry(archive))):
        if number < 200:
            for key, start in (("captured", "== dumpstate: "), ("build", "Build: "), ("android_sdk", "Android SDK version: "), ("uptime", "Uptime: ")):
                if facts[key] is None and line.startswith(start):
                    facts[key] = clean_device_text(line[len(start):].partition(",  load")[0], limit=120)
                    if key == "uptime":
                        facts[key] = re.sub(r"\b0 (?:weeks|days|hours), ", "", facts[key])
        if in_boots:
            boots.append(line)
            in_boots = not line.endswith("]") and len(boots) < 50
        elif line.startswith("[persist.sys.boot.reason.history]: ") and not boots:
            boots.append(line.partition(": ")[2])
            in_boots = not line.endswith("]")
        elif line.startswith("DUMP OF SERVICE "):
            section = line.removeprefix("DUMP OF SERVICE ").split(":")[0].split()[-1]
        elif line.startswith("ACTIVITY MANAGER PROCESS EXIT INFO"):
            section, when = "exits", None
        elif line.startswith("------ "):
            section = None
        elif section == "exits":
            if line and not line.startswith((" ", "Last Timestamp")):
                section = None
            elif stamp := _EXIT_STAMP.search(line):
                when = stamp[1]
            elif when and (reason := _EXIT_REASON.search(line)):
                if kind := EXIT_KINDS.get(int(reason[2])):
                    _event(events, kind, reason[1], when)
                when = None
        elif section == "dropbox":
            if (entry := _DROPBOX.match(line)) and (kind := DROPBOX_KINDS.get(entry[2])):
                _event(events, kind, None, entry[1])
        elif section == "batterystats":
            if entry := _UID.match(line):
                use.setdefault(str(10000 + int(entry[3])) if entry[3] else entry[1], float(entry[4]) if _number(entry[4]) else 0.0)
            elif match := re.fullmatch(r"\s+Time on battery: (.{1,40}?) \(.*", line):
                battery["time_on_battery"] = battery["time_on_battery"] or re.sub(r" [0-9]+ms$", "", match[1])
            elif match := re.fullmatch(r"\s+(Discharge|Estimated battery capacity): ([0-9]{1,6}) mAh.*", line):
                key = "discharge_mah" if match[1] == "Discharge" else "capacity_mah"
                battery[key] = battery[key] if battery[key] is not None else int(match[2])
        elif section == "package":
            if entry := _PACKAGE.match(line):
                package = entry[1]
            elif package and (match := re.fullmatch(r"    (?:appId|userId)=([0-9]{1,8})", line)):
                names.setdefault(match[1], []).append(package)
                package = None
    _tombstones(archive, events)
    top = sorted(((uid, amount) for uid, amount in use.items() if amount >= 1), key=lambda item: -item[1])[:MAX_BATTERY]
    battery["top"] = [{"app": _owner(names.get(uid, []), uid), "mah": round(amount, 1)} for uid, amount in top]
    rows = sorted(events.values(), key=lambda row: row["last"], reverse=True)
    rows.sort(key=lambda row: row["kind"] == "used_too_much")  # Android's own tidying: least interesting, so last
    starts = _boots(boots)
    report = {"schema_version": 1, "status": "summarised", "exit_code": 0, "file": clean_device_text(str(path), limit=1000), **facts,
              "starts": starts, "events": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS, "battery": battery, "mutations": [], "note": PRIVATE}
    return {**report, "summary": _summary(rows, starts)}


def _number(text: str) -> bool:
    return re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text) is not None


def _owner(packages: list[str], uid: str) -> str:
    if len(packages) == 1:
        return packages[0]
    system = {"0": "the system's core", "1000": "Android system"}.get(uid)
    return system or (f"{packages[0]} and {len(packages) - 1} more with the same ID" if packages else f"unknown app (ID {uid})")


def _summary(rows: list[dict[str, Any]], starts: list[dict[str, Any]]) -> str:
    apps = [row for row in rows if row["app"]]
    crashes = sum(row["count"] for row in apps if row["kind"] in {"crash", "native_crash"})
    freezes = sum(row["count"] for row in apps if row["kind"] == "freeze")
    system = sum(row["count"] for row in rows if not row["app"])
    odd = sum(row["unexpected"] is True for row in starts)
    if not rows and not odd:
        return "The report shows no crash, freeze or unexpected restart."
    return (f"Recorded: {_count(crashes, 'app crash', 'app crashes')}, {_count(freezes, 'app freeze', 'app freezes')}, "
            f"{_count(system, 'problem in Android itself', 'problems in Android itself')} and "
            f"{_count(odd, 'unexpected restart', 'unexpected restarts')}.")


def _count(number: int, one: str, many: str) -> str:
    return f"{number or 'no'} {one if number == 1 else many}"


@operation("Collecting a bug report")
def capture(serial: str, save: Path) -> dict[str, Any]:
    """Android writes the report, ADAPT copies it to a new file and reads it here."""
    validate_target(serial)
    save = save.expanduser().absolute()
    if save.suffix.lower() != ".zip":
        raise BugReportError("Choose a new file that ends in .zip for the bug report.")
    if save.exists() or not save.parent.is_dir():
        raise BugReportError("Choose a new file in a folder that exists. ADAPT does not replace files.")
    session = dev.Session(serial)
    if session.query(["get-state"])["text"] != "device":
        raise tagged(dev.DevelopmentError("The selected phone is unavailable."), "device.unanswered")
    adb = resolve_adb()
    if adb is None:
        raise tagged(dev.DevelopmentError("ADB is missing; run adapt setup."), "adb.not_found")
    with tempfile.TemporaryDirectory(prefix=".adapt-bug-report-", dir=save.parent) as folder:
        partial = Path(folder) / "report.zip"
        try:
            done = subprocess.run([str(adb), *validate_adb_args(["-s", serial, "bugreport", str(partial)])],
                                  capture_output=True, check=False, timeout=CAPTURE_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise tagged(BugReportError("The phone did not finish the bug report in 15 minutes."), "device.unanswered") from exc
        if done.returncode or not partial.is_file():
            raise tagged(BugReportError("The phone did not finish the bug report."), "device.command_failed")
        report = summarise(partial)
        try:
            os.link(partial, save)  # fails when the name was taken meanwhile, unlike a rename on some systems
        except OSError:
            if save.exists():
                raise BugReportError("Another program created that file meanwhile. Choose a new name.") from None
            partial.rename(save)
    return {**report, "file": clean_device_text(str(save), limit=1000), "size_bytes": save.stat().st_size,
            "mutations": ["Android made a bug report and keeps its own copy until it cleans up"]}


def render(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"], (f"Phone: build {report['build'] or 'unknown'}, {report['uptime'] or 'running time unknown'}. "
                                 f"Taken at {(report['captured'] or 'an unknown time').strip('= ')} (the phone's time).")]
    for row in report["events"][:MAX_SHOWN]:
        times = f"{row['count']} times, last at {row['last']}" if row["count"] > 1 else f"at {row['last']}"
        text = KIND_TEXT[row["kind"]]
        lines.append(f"  {clean_device_text(row['app'])} {text}, {times}" if row["app"] else f"  {text}, {times}")
    if len(report["events"]) > MAX_SHOWN:
        lines.append(f"  ... and {len(report['events']) - MAX_SHOWN} more. --json lists them.")
    if report["starts"]:
        lines.append("Last starts of the phone, newest first:")
        for row in report["starts"]:
            lines.append(f"  {row['at_utc'] + ' UTC' if row['at_utc'] else 'time unknown'}: {row['meaning'] or 'reason'} ({row['reason']})")
    battery = report["battery"]
    if battery["top"]:
        used = f"{battery['discharge_mah']} mAh used" if battery["discharge_mah"] is not None else "use"
        lines.append(f"Battery since the last charge: {used} in {battery['time_on_battery'] or 'an unknown time'}. Android's estimate by app:")
        lines += [f"  {row['app']}: {row['mah']:g} mAh" for row in battery["top"]]
    return [*lines, f"File: {report['file']}", report["note"]]


def _emit(run: Any, json_output: bool) -> None:
    failure_id: str | None = None
    context = FailureContext.from_runtime()
    try:
        report = run()
    except ValueError as exc:
        failure_id = classify(exc)
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), limit=1000)}
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in [report["error"]] if "error" in report else render(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])


_JSON = typer.Option(False, "--json", help="Emit one JSON report.")
_SAVE = typer.Option(..., "--save", help="New .zip file on your computer for the full bug report.")
_FILE = typer.Argument(..., help="A bug report .zip on your computer.")


@dev.logs_app.command("bug-report")
def bug_report_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`."),
    save: Path = _SAVE,
    json_output: bool = _JSON,
) -> None:
    """Save one Android bug report on your computer and show its crashes, restarts and battery use."""
    _emit(lambda: capture(serial, save), json_output)


@dev.logs_app.command("bug-summary")
def bug_summary_command(
    file: Path = _FILE,
    json_output: bool = _JSON,
) -> None:
    """Show the crashes, restarts and battery use in a saved bug report, without a phone."""
    _emit(lambda: summarise(file), json_output)
