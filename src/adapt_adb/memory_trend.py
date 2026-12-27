"""Bounded, counters-only memory observations for one app process."""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb import safety
from adapt_adb.adb import resolve_adb
from adapt_adb.app_evidence import _guard_and_run, parse_meminfo
from adapt_adb.cli_flow import execute_flow
from adapt_adb.device_state import validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.flow import FlowValidationError

NOTE = "Growth is a clue, not proof of a leak. Counters do not identify retained objects."
RULE = "After warm-up: at least 3 samples; growing means at least 3 of 4 steps rise (or all if fewer), and total rises over 10 MiB. Steady means range at most 5 MiB. Otherwise unclear."
HEADER = re.compile(r"(?m)^\*\*\s*MEMINFO in pid\s+(\d+)\s+\[([^\]]+)\]\s*\*\*\s*$")


def _error(message: str, failure_id: str = "app.memory_trend_invalid") -> ValueError:
    return tagged(dev.DevelopmentError(message), failure_id)


def _start_identity(text: str, pid: int) -> int | None:
    # /proc/PID/stat field 2 is parenthesized and can itself contain spaces or ')'.
    match = re.fullmatch(r"\s*(\d+)\s+\(.*\)\s+(.+?)\s*", text, re.DOTALL)
    if not match or int(match[1]) != pid:
        return None
    fields = match[2].split()
    if len(fields) < 20 or not re.fullmatch(r"[0-9]{1,20}", fields[19]):
        return None
    return int(fields[19])


def _services(text: str, package: str) -> int | None:
    if not re.search(r"(?m)^\s*(?:ACTIVITY MANAGER SERVICES|User [0-9]+ active services|\(nothing\))", text):
        return None
    blocks = re.split(r"(?m)^\s*\* ServiceRecord\{", text)
    count = 0
    for block in blocks[1:]:
        head = block.splitlines()[0]
        if not re.search(r"(?:^|\s)" + re.escape(package) + r"/[^\s}]+", head):
            continue
        app = re.search(r"(?m)^\s*app=(.*)$", block)
        if not app:
            return None
        if re.search(r"ProcessRecord\{[^\n]*\s[0-9]+:" + re.escape(package) + r"(?::[^/\s]+)?/", app[1]):
            count += 1
        elif app[1].strip() not in {"null", "None"}:
            return None
    return count


def judge(samples: list[dict[str, Any]], *, interrupted: bool = False) -> tuple[str, str]:
    identities = [(s.get("pid"), s.get("start_ticks")) for s in samples]
    known = [pair for pair in identities if None not in pair]
    if len(set(known)) > 1:
        return "unclear", "Your app restarted; samples across the restart were not compared."
    if any(None in pair for pair in identities):
        return "unclear", "A process identity was unreadable."
    if interrupted or len(samples) < 4:
        return "unclear", "Too few complete samples or the run stopped early."
    keys = ("total_pss_kb", "private_dirty_kb", "java_heap_kb", "native_heap_kb")
    if any(any(s.get(k) is None for k in keys) for s in samples):
        return "unclear", "At least one memory counter was unreadable."
    values = [s["total_pss_kb"] for s in samples[1:]]
    steps = [b - a for a, b in pairwise(values)]
    rising = sum(x > 0 for x in steps)
    delta = values[-1] - values[0]
    detail = f"After warm-up: change {delta / 1024:+.1f} MiB; {rising}/{len(steps)} steps rose; range {(max(values)-min(values))/1024:.1f} MiB."
    if delta > 10 * 1024 and rising >= max(1, len(steps) - len(steps) // 4):
        return "growing", detail
    if max(values) - min(values) <= 5 * 1024:
        return "steady", detail
    return "unclear", detail


def memory_trend(serial: str, package: str, *, flow: Path | None = None, cycles: int = 5,
                 interval: int = 5, yes: bool = False) -> dict[str, Any]:
    validate_target(serial)
    dev.validate_package(package)
    if type(cycles) is not int or not 4 <= cycles <= 20 or type(interval) is not int or not 1 <= interval <= 60:
        raise _error("Use 4 to 20 cycles and an interval of 1 to 60 seconds.")
    if flow is not None:
        try:
            preview = execute_flow(flow, devices=[serial], yes=False)
        except FlowValidationError as exc:
            raise _error("The flow could not be validated.") from exc
        if preview.get("package") != package:
            raise _error("The flow must declare the selected package exactly.")
        if not yes:
            raise _error("Running a flow acts on your phone. Review it with adapt flow run, then add --yes.")
    adb = resolve_adb()
    if adb is None:
        raise _error("ADB is missing; run adapt setup.", "adb.not_found")
    checked = [False]

    def query(args: list[str]) -> dict[str, Any]:
        if (args[:2] == ["shell", "cat"] or args[:4] == ["shell", "dumpsys", "activity", "services"]) and (
            safety.match_agent_shell_shape(["-s", serial, *args]) not in {"memory_process_stat", "memory_services"}
        ):
            raise _error("The device read was refused.")
        return _guard_and_run(adb, serial, args, runner=subprocess.run, timeout=20, preflight_checked=checked)

    samples: list[dict[str, Any]] = []
    stopped = None
    for cycle in range(1, cycles + 1):
        if flow is not None:
            try:
                outcome = execute_flow(flow, devices=[serial], yes=True)
            except FlowValidationError:
                stopped = "flow_failed"
                break
            if not outcome.get("ok"):
                stopped = "flow_failed"
                break
        elif cycle > 1:
            time.sleep(interval)
        result = query(["shell", "dumpsys", "meminfo", package])
        text = result["stdout"] if result["status"] == "observed" else ""
        matches = [(int(m[1]), m[2]) for m in HEADER.finditer(text)]
        owned = [(pid, name) for pid, name in matches if name == package or name.startswith(package + ":")]
        main = [pid for pid, name in owned if name == package]
        if not samples and result["status"] == "observed" and re.search(r"No process found for:", text, re.IGNORECASE):
            raise _error("Your app is not running on the selected phone.", "app.memory_not_running")
        pid = main[0] if len(main) == 1 else None
        metrics = parse_meminfo(text, package) if pid is not None else {}
        stat = query(["shell", "cat", f"/proc/{pid}/stat"]) if pid else {"status": "unavailable", "stdout": ""}
        identity = _start_identity(stat["stdout"], pid) if pid and stat["status"] == "observed" else None
        # A second meminfo read brackets stat: a PID change during collection invalidates it.
        confirm = query(["shell", "dumpsys", "meminfo", package]) if pid else {"status": "unavailable", "stdout": ""}
        confirmed = [int(m[1]) for m in HEADER.finditer(confirm["stdout"]) if m[2] == package]
        stat2 = query(["shell", "cat", f"/proc/{pid}/stat"]) if pid and confirmed == [pid] else {"status": "unavailable", "stdout": ""}
        if identity is None or stat2["status"] != "observed" or _start_identity(stat2["stdout"], pid) != identity:
            identity = None
        services = query(["shell", "dumpsys", "activity", "services", package])
        sample = {"cycle": cycle, "time": datetime.now(UTC).isoformat(), "pid": pid,
                  "start_ticks": identity, "process_count": len(owned) if matches else None,
                  "running_services": _services(services["stdout"], package) if services["status"] == "observed" else None,
                  "reason": None if pid and identity is not None else "process_identity_unavailable",
                  "missing_reasons": metrics.get("missing_reasons", {"memory": result["status"] if result["status"] != "observed" else "main_process_unavailable"}),
                  "services_reason": None if services["status"] == "observed" and _services(services["stdout"], package) is not None else "unavailable_or_unrecognized"}
        for key in ("total_pss_kb", "private_dirty_kb", "java_heap_kb", "native_heap_kb"):
            sample[key] = metrics.get(key)
        samples.append(sample)
    verdict, detail = judge(samples, interrupted=bool(stopped) or len(samples) != cycles)
    return {"schema_version": 1, "status": stopped or "completed", "exit_code": 1 if stopped else 0,
            "package": package, "samples": samples, "verdict": verdict, "detail": detail,
            "rule": RULE, "note": NOTE}


def _render(report: dict[str, Any]) -> str:
    lines = ["Cycle   Total MiB   Java MiB   Native MiB"]
    def mb(value: int | None) -> str:
        return f"{value / 1024:.1f}" if value is not None else "unknown"
    for row in report["samples"]:
        lines.append(f"{row['cycle']:>5}   {mb(row['total_pss_kb']):>9}   {mb(row['java_heap_kb']):>8}   {mb(row['native_heap_kb']):>10}")
    service_counts = ", ".join(str(s["running_services"]) if s["running_services"] is not None else "unknown" for s in report["samples"])
    lines.extend((f"Verdict: {report['verdict']}. {report['detail']}", f"Running services by cycle: {service_counts}.",
                  f"How it is judged: {report['rule']}", report["note"]))
    if report["status"] == "flow_failed":
        lines.append("The flow failed; later cycles were not run.")
    return "\n".join(lines)


@dev.app_app.command("memory-trend")
def memory_trend_command(serial: str = typer.Option(..., "--serial", "-s"),
                         package: str = typer.Option(..., "--package"),
                         flow: Path | None = typer.Option(None, "--flow"),  # noqa: B008
                         cycles: int = typer.Option(5, "--cycles"),
                         interval: int = typer.Option(5, "--interval"),
                         yes: bool = typer.Option(False, "--yes", help="Approve running the flow on your phone."),
                         json_output: bool = typer.Option(False, "--json")) -> None:
    """Watch app memory or run an approved flow between samples."""
    try:
        report = memory_trend(serial, package, flow=flow, cycles=cycles, interval=interval, yes=yes)
        failure_id = "app.memory_flow_failed" if report["status"] == "flow_failed" else None
    except ValueError as exc:
        failure_id = classify(exc)
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": str(exc)}
    if failure_id:
        if json_output:
            report = attach_failure(report, failure_id, FailureContext.from_runtime(command="app memory-trend"))
        else:
            if "error" in report:
                typer.echo(report["error"], err=True)
            emit_failure(failure_id, FailureContext.from_runtime(command="app memory-trend"))
    if json_output:
        typer.echo(json.dumps(report, indent=2))
    elif "samples" in report:
        typer.echo(_render(report))
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
