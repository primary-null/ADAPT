"""Measure one approved flow against a short, owned Perfetto capture."""
from __future__ import annotations

import csv
import errno
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb import safety
from adapt_adb.adb import resolve_adb
from adapt_adb.app_evidence import AppEvidenceError, _validate_new_output_path
from adapt_adb.cli_flow import call_step_tool
from adapt_adb.dev_options import DeviceIdentity, DevOptionsError, _device_lock
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.flow import FlowValidationError, bind_flow, load_flow_file, run_steps
from adapt_adb.mcp.leases import LeaseLockTimeout, LeaseManager
from adapt_adb.tool_catalog import TOOL_CATALOG, locate_tool

MAX_BYTES = 32 * 1024 * 1024
MAX_READ = 1024 * 1024
NS = 1_000_000_000
UPTIME_TICK = 10_000_000
MAX_CLOCK_ERROR = 100_000_000  # every step window is shortened by the measured error, so this only bounds the loss
CLOCK_READS = 5
SETTLE_S = 0.5  # the first data arrives a little after the session starts
_now_ns = time.perf_counter_ns
NOTE = "This trace cannot prove why a step was slow or how your app performs in other runs."
SCALES = ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")
DETACHED_CONSOLE = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                    else {"start_new_session": True})

CONFIG = """\
buffers {{ size_kb: 32768 fill_policy: RING_BUFFER }}
data_sources {{ config {{ name: "android.surfaceflinger.frametimeline" }} }}
data_sources {{ config {{ name: "linux.process_stats"
  process_stats_config {{ scan_all_processes_on_start: true }} }} }}
data_sources {{ config {{ name: "linux.ftrace" ftrace_config {{
  ftrace_events: "sched/sched_switch"
  ftrace_events: "sched/sched_waking"
  ftrace_events: "sched/sched_blocked_reason"
  atrace_categories: "view"
  atrace_categories: "gfx"
  atrace_categories: "input"
  atrace_categories: "am"
  atrace_apps: "{package}"
}} }} }}
duration_ms: {duration_ms}
write_into_file: true
file_write_period_ms: 500
flush_period_ms: 2000
max_file_size_bytes: 33554432
flush_timeout_ms: 2000
data_source_stop_timeout_ms: 2000
"""

# A process recorded while it starts can keep its launcher's name. Its main thread already has the
# app's: Android gives a thread the last 15 characters of the package.
TARGET = """\
SELECT upid FROM process WHERE uid = {uid} AND (name = '{package}'
      OR (name IN ('zygote', 'zygote64', 'usap32', 'usap64', '<pre-initialized>') AND upid IN (
        SELECT upid FROM thread WHERE is_main_thread = 1 AND name = substr('{package}', -15))))"""

TRACE_META = """\
SELECT trace_start() AS start_ns, trace_end() AS end_ns,
  min(ts-clock_value) AS boot_offset_min, max(ts-clock_value) AS boot_offset_max,
  (SELECT count(*) FROM stats WHERE value > 0 AND
    (severity IN ('data_loss', 'error') OR name IN (
      'ftrace_cpu_overrun_delta', 'traced_buf_chunks_discarded', 'traced_buf_chunks_overwritten'
    ))) AS losses,
  EXISTS(SELECT 1 FROM actual_frame_timeline_slice WHERE upid IN (""" + TARGET + """)) AS target_frames
FROM clock_snapshot WHERE clock_id = 6;
"""

# All text from the trace stays inside SQL. The output contains bounded aggregates only.
STEP_SQL = """\
WITH RECURSIVE
  windows(step, lo, hi) AS (VALUES {windows}),
  target AS (""" + TARGET + """),
  frames AS (
    SELECT w.step, f.id, f.dur, f.present_type AS present, f.on_time_finish AS on_time,
      coalesce(f.jank_type, 'Unspecified') AS jank
    FROM windows w JOIN actual_frame_timeline_slice f ON f.ts >= w.lo AND f.ts < w.hi
    JOIN target USING (upid)
  ),
  labels(id, label, rest) AS (
    SELECT id, '', jank || ',' FROM frames
    UNION ALL
    SELECT id, trim(substr(rest, 1, instr(rest, ',') - 1)), substr(rest, instr(rest, ',') + 1)
    FROM labels WHERE rest != ''
  ),
  fault AS (
    SELECT id,
      max(label = 'App Deadline Missed') AS app,
      max(label IN ('SurfaceFlinger CPU Deadline Missed', 'SurfaceFlinger GPU Deadline Missed',
                    'SurfaceFlinger Scheduling', 'Display HAL')) AS system,
      max(label = 'Display not ON') AS display_off,
      max(label = 'Non Animating') AS non_animating,
      max(label NOT IN ('', 'None', 'App Deadline Missed', 'SurfaceFlinger CPU Deadline Missed',
          'SurfaceFlinger GPU Deadline Missed', 'SurfaceFlinger Scheduling', 'Display HAL',
          'Display not ON', 'Dropped Frame', 'Buffer Stuffing', 'Prediction Error',
          'App Resynced Jitter', 'Non Animating')) AS other
    FROM labels GROUP BY id
  ),
  frame_counts AS (
    SELECT step, count(*) AS frames,
      sum(present IN ('On-time Present', 'Early Present', 'Late Present')) AS presented,
      sum(present = 'Dropped Frame' OR (app AND on_time = 0)
          OR (system AND present = 'Late Present')) AS missed,
      sum(app AND on_time = 0) AS app_missed,
      sum(system AND present IN ('Late Present', 'Dropped Frame')) AS system_missed,
      sum(other) AS unrecognized_labels,
      sum(display_off OR dur <= 0 OR (coalesce(present, 'Unknown') NOT IN
          ('On-time Present', 'Early Present', 'Late Present', 'Dropped Frame')
          AND NOT (present IS 'Unspecified Present' AND non_animating AND NOT other))) AS unusable,
      max(dur) AS longest_ns
    FROM frames JOIN fault USING (id) GROUP BY step
  ),
  main_states AS (
    SELECT s.ts, s.dur, s.state, s.io_wait FROM thread_state s
    JOIN thread t USING (utid) JOIN target USING (upid)
    WHERE t.is_main_thread = 1 AND s.dur > 0
  ),
  state_spans AS (
    SELECT w.step, s.state, s.io_wait, min(w.hi, s.ts+s.dur)-max(w.lo, s.ts) AS span
    FROM windows w JOIN main_states s ON s.ts < w.hi AND s.ts+s.dur > w.lo
  ),
  times AS (
    SELECT step, sum(span) AS covered_ns,
      sum(CASE WHEN state = 'Running' THEN span ELSE 0 END) AS running_ns,
      sum(CASE WHEN state IN ('R', 'R+') THEN span ELSE 0 END) AS runnable_ns,
      sum(CASE WHEN state = 'S' OR state GLOB 'D*' THEN span ELSE 0 END) AS blocked_ns,
      CASE WHEN (SELECT count(*) FROM main_states WHERE io_wait IN (0, 1) AND state GLOB 'D*') > 0
        AND sum(CASE WHEN state GLOB 'D*' AND io_wait IS NULL THEN span ELSE 0 END) = 0
        THEN sum(CASE WHEN state GLOB 'D*' AND io_wait = 1 THEN span ELSE 0 END)
      END AS disk_ns
    FROM state_spans GROUP BY step
  )
SELECT w.step, coalesce(f.frames, 0) AS frames, f.presented, f.missed, f.app_missed, f.system_missed,
  f.unrecognized_labels, f.unusable, f.longest_ns, t.covered_ns, t.running_ns, t.runnable_ns,
  t.blocked_ns, t.disk_ns
FROM windows w LEFT JOIN frame_counts f USING (step) LEFT JOIN times t USING (step)
ORDER BY w.step;
"""

META_FIELDS = ("start_ns", "end_ns", "boot_offset_min", "boot_offset_max", "losses", "target_frames")
STEP_FIELDS = ("step", "frames", "presented", "missed", "app_missed", "system_missed",
               "unrecognized_labels", "unusable", "longest_ns", "covered_ns", "running_ns",
               "runnable_ns", "blocked_ns", "disk_ns")


def _error(kind: str, message: str) -> ValueError:
    return tagged(ValueError(message), f"app.trace_{kind}")


def _text(proc: subprocess.CompletedProcess[bytes]) -> str:
    if proc.returncode != 0 or len(proc.stdout) > MAX_READ:
        return ""
    return proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()  # Windows can receive CRLF


class Phone:
    def __init__(self, serial: str, adb: Path):
        self.serial, self.adb = serial, adb
        preflight_adb_server(adb, ["-s", serial, "get-state"])
        if _text(self.run(["get-state"])) != "device":
            raise tagged(ValueError("The selected phone is unavailable."), "device.unanswered")

    def argv(self, args: list[str]) -> list[str]:
        tokens = safety.validate_adb_args(["-s", self.serial, *args])
        if args[0] == "shell":
            allowed = (safety.match_agent_shell_shape(tokens) or "").startswith("trace_")
        elif args[0] == "pull":
            allowed = len(args) == 3 and safety.TRACE_FLOW_PATH.fullmatch(args[1]) is not None
        else:
            allowed = args == ["get-state"]
        if not allowed:
            raise _error("capture", "ADAPT refused an unexpected trace command.")
        return [str(self.adb), *tokens]

    def run(self, args: list[str], *, timeout: int = 4) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(self.argv(args), check=False, capture_output=True, timeout=timeout, **DETACHED_CONSOLE)
        except (OSError, subprocess.TimeoutExpired):
            return subprocess.CompletedProcess([], -1, b"", b"")

    def shell(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return self.run(["shell", "-T", *args])

    def read(self, *args: str) -> str:
        return _text(self.shell(*args))

    def hardware(self) -> tuple[str, str]:
        return self.read("getprop", "ro.serialno"), self.read("getprop", "ro.build.fingerprint")

    def identity(self) -> DeviceIdentity:
        hardware, fingerprint = self.hardware()
        user = self.read("am", "get-current-user")
        if (not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", hardware)
                or hardware.lower() in {"unknown", "null"}
                or not re.fullmatch(r"[!-~]{1,2048}", fingerprint)
                or fingerprint.lower() in {"unknown", "null"}
                or not re.fullmatch(r"[0-9]{1,5}", user)):
            raise _error("identity", "The phone's hardware, build or Android user could not be verified.")
        return DeviceIdentity(hardware, fingerprint, int(user))

    def app_identity(self, package: str, user: int) -> tuple[int, int]:
        listing = self.read("pm", "list", "packages", "-U", "--user", str(user), package)
        uids = re.findall(rf"(?m)^package:{re.escape(package)} uid:([0-9]{{1,10}})$", listing)
        dump = self.read("dumpsys", "package", package) if len(uids) == 1 else ""
        version = dev.parse_package_dump(dump, package)["version_code"]
        if version is None or len(uids) != 1 or int(uids[0]) // 100000 != user:
            raise _error("identity", "Your app's exact installation, UID or version could not be verified.")
        return int(uids[0]), version

    def sessions(self) -> int:
        return self.session_counts()[0]

    def session_counts(self) -> tuple[int, int]:
        """All tracing sessions on the phone, and how many of them are recording."""
        answer = self.read("perfetto", "--query")
        count = re.findall(r"(?m)^Tracing sessions: ([0-9]{1,8}) \(started: ([0-9]{1,8})\)\s*$", answer)
        if len(count) != 1 or not re.search(r"(?m)^Service: \S+", answer):
            raise _error("service", "The phone's tracing service or active session count could not be read.")
        return int(count[0][0]), int(count[0][1])

    def screen(self) -> None:
        power = self.read("dumpsys", "power")
        policy = self.read("dumpsys", "window", "policy")
        wake = re.findall(r"(?m)^\s*mWakefulness=([A-Za-z]+)\s*$", power)  # newer builds repeat it as a number
        # The policy dump contains a KeyguardServiceDelegate block on AOSP.
        delegate = re.search(r"(?m)^( *)KeyguardServiceDelegate[ \t]*:?[ \t]*$", policy)
        showing = []
        restricted = False
        if delegate:
            indent = len(delegate[1])
            for line in policy[delegate.end():].splitlines():
                if not line.strip():
                    continue
                if len(line) - len(line.lstrip(" ")) <= indent:
                    break
                if match := re.fullmatch(r"\s*showing=(true|false)\s*", line):
                    showing.append(match[1])
                restricted |= bool(re.fullmatch(r"\s*inputRestricted=true\s*", line))
        showing.extend(re.findall(r"\b(?:isStatusBarKeyguard|mShowingLockscreen)=(true|false)\b", policy))
        if wake != ["Awake"] or not showing or "true" in showing or restricted:
            raise _error("screen", "The phone's screen is off, locked or could not be verified as unlocked.")
        # Android 16 and later drop both display lines but still say whether the display is held on.
        held = re.findall(r"(?m)^\s*mHoldingDisplaySuspendBlocker=(true|false)\s*$", power)
        if (re.search(r"\bmScreenOnFully=false\b", policy) or "false" in held
                or re.search(r"(?m)^\s*Display Power: state=(?!ON\b)\w+", power)):
            raise _error("screen", "The phone's screen is off or still turning on.")
        if (held != ["true"] and not re.search(r"\bmScreenOnFully=true\b", policy)
                and not re.search(r"(?m)^\s*Display Power: state=ON\b", power)):
            raise _error("screen", "The phone did not confirm that its screen was on.")

    def absent(self, path: str) -> bool:
        return all(self.shell(*args).returncode == 0 for args in (
            ("test", "-x", "/data/misc/perfetto-traces"),
            ("test", "!", "-e", path), ("test", "!", "-L", path),
        ))


@contextmanager
def _interrupts(cancel: threading.Event, interrupted: threading.Event) -> Iterator[None]:
    """Defer Ctrl+C through bounded cleanup, even when it arrives more than once."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handle(_signum: int, _frame: Any) -> None:
        interrupted.set()
        cancel.set()

    old = signal.signal(signal.SIGINT, handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


class Capture:
    """The foreground adb client is our completion handle; no remote PID is signalled."""

    def __init__(self, phone: Phone, path: str, seconds: int, diagnostic: Any):
        self.argv = phone.argv(["shell", "-T", "perfetto", "--txt", "-c", "-", "-o", path])
        self.diagnostic = diagnostic
        self.seconds = seconds
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self, package: str) -> None:
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=self.diagnostic, **DETACHED_CONSOLE)
        assert self.proc.stdin is not None
        with self.proc.stdin as stream:
            stream.write(CONFIG.format(package=package, duration_ms=self.seconds * 1000).encode("ascii"))

    def started(self, phone: Phone, cancelled: threading.Event) -> bool:
        """Ask the phone until the session runs. Android 16 has no start notification to wait for."""
        assert self.proc is not None
        deadline = time.monotonic() + 6
        while not cancelled.is_set() and time.monotonic() < deadline and self.proc.poll() is None:
            total, running = phone.session_counts()
            if total > 1:
                raise _error("busy", "Another tracing session appeared while the capture started.")
            if running:
                return not cancelled.wait(SETTLE_S)
            time.sleep(0.1)
        return False

    def finish(self) -> int | None:
        if self.proc is None:
            return None
        try:
            return self.proc.wait(timeout=self.seconds + 10)
        except subprocess.TimeoutExpired:
            # Stop the local transport client. The remote configuration has its own duration limit.
            self.proc.kill()
            self.proc.wait(timeout=2)
            return None

    def problem(self) -> str:
        self.diagnostic.seek(0)
        raw = self.diagnostic.read(8192).lower()
        if b"no space left" in raw or b"enospc" in raw:
            return "storage"
        return "capture"


def _clock(phone: Phone) -> tuple[int, int] | None:
    """The range that holds the phone's clock minus this computer's, narrowed by several readings."""
    low = high = None
    for _ in range(CLOCK_READS):
        reading = _clock_once(phone)
        if reading is None:
            continue
        low = reading[0] if low is None else max(low, reading[0])
        high = reading[1] if high is None else min(high, reading[1])
    # Readings that contradict each other mean that a clock jumped.
    return None if low is None or high is None or low > high else (low, high)


def _clock_once(phone: Phone) -> tuple[int, int] | None:
    before = _now_ns()
    text = phone.read("cat", "/proc/uptime")
    after = _now_ns()
    uptime = re.fullmatch(r"([0-9]{1,9})\.([0-9]{2})\s+[0-9]{1,12}\.[0-9]{2}", text)
    if not uptime:
        return None
    boot_ns = int(uptime[1]) * NS + int(uptime[2]) * UPTIME_TICK
    return boot_ns - after, boot_ns + UPTIME_TICK - before


def _clock_match(first: tuple[int, int] | None, last: tuple[int, int] | None) -> tuple[int, int] | None:
    if first is None or last is None or max(first[0], last[0]) > min(first[1], last[1]):
        return None
    # Use the wider bracket for times between the readings. Includes uptime rounding and adb latency.
    lo, hi = min(first[0], last[0]), max(first[1], last[1])
    return (lo, hi) if hi - lo <= 2 * MAX_CLOCK_ERROR else None


def _journey(phone: Phone, steps: list[dict[str, Any]], deadline: float, cancel: threading.Event,
             windows: list[tuple[int, int]], report: dict[str, Any]) -> None:
    from adapt_adb.mcp.tools import reset_cancel_event, set_cancel_event

    timer = threading.Timer(max(0, deadline - time.monotonic()), cancel.set)
    timer.daemon = True
    token = set_cancel_event(cancel)
    try:
        timer.start()
        for index, step in enumerate(steps):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancel.is_set():
                raise _error("flow_timeout", "The flow exceeded the time left in the capture.")
            start = _now_ns()
            try:
                outcome = run_steps([step], call_step_tool, device=phone.serial,
                                    timeout_s=remaining, cancelled=cancel.is_set)
                report["steps"][index]["flow_status"] = outcome["status"]
            finally:
                windows.append((start, _now_ns()))
            if cancel.is_set() or time.monotonic() >= deadline:
                raise _error("flow_timeout", "The flow exceeded the time left in the capture.")
            if outcome["status"] != "passed":
                raise _error("flow", "A flow step failed. Later steps were skipped.")
    finally:
        timer.cancel()
        reset_cancel_event(token)


def _query(processor: str, trace: Path, sql: str, fields: tuple[str, ...]) -> list[dict[str, int | None]]:
    source = trace.with_name("query.sql")
    try:
        source.write_text(sql, encoding="utf-8")
        output = subprocess.run([processor, "-q", str(source), str(trace)], check=False,
                                capture_output=True, timeout=12, **DETACHED_CONSOLE)
        if output.returncode or len(output.stdout) > 16_384:
            raise ValueError
        parsed = list(csv.reader(io.StringIO(output.stdout.decode("utf-8")), strict=True))
        if not parsed or parsed[0] != list(fields) or len(parsed) > 21:
            raise ValueError
        rows = []
        for row in parsed[1:]:
            if len(row) != len(fields) or any(not re.fullmatch(r"\[NULL\]|-?[0-9]{1,19}", value) for value in row):
                raise ValueError
            rows.append({key: None if value == "[NULL]" else int(value) for key, value in zip(fields, row)})
        return rows
    except subprocess.TimeoutExpired:
        raise _error("query_timeout", "Trace Processor ran out of time reading the trace.") from None
    except (OSError, ValueError, csv.Error):
        raise _error("query", "Trace Processor could not read the expected trace data.") from None


def _ms(ns: int | None) -> float | None:
    return round(ns / 1_000_000, 2) if ns is not None else None


def _measure(report: dict[str, Any], trace: Path, processor: str, uid: int,
             clock: tuple[int, int] | None, windows: list[tuple[int, int]]) -> None:
    size = trace.stat().st_size
    if not size:
        raise _error("empty", "The phone returned an empty trace.")
    if size >= MAX_BYTES:
        raise _error("loss", "The trace reached its file size limit.")
    package = dev.validate_package(report["package"])
    metas = _query(processor, trace, TRACE_META.format(package=package, uid=int(uid)), META_FIELDS)
    if len(metas) != 1:
        raise _error("query", "Trace Processor did not return the expected trace summary.")
    meta = metas[0]
    if meta["losses"]:
        raise _error("loss", "Perfetto reported lost or unreadable trace data.")
    start, end = meta["start_ns"], meta["end_ns"]
    if start is None or end is None or end <= start:
        raise _error("empty", "The trace contained no usable time range.")
    if clock is None or meta["boot_offset_min"] is None or meta["boot_offset_min"] != meta["boot_offset_max"]:
        raise _error("clock", "The flow's clock could not be matched to the trace.")
    low, high = (bound + meta["boot_offset_min"] for bound in clock)
    report["clock"] = {"status": "matched", "uncertainty_ms": _ms((high - low + 1) // 2)}
    safe = {}
    for number, (before, after) in enumerate(windows, 1):
        step = report["steps"][number - 1]
        step["start_trace_ns"], step["end_trace_ns"] = before + (low + high) // 2, after + (low + high) // 2
        lo, hi = before + high, after + low
        if lo >= hi or before + low < start or after + high > end:
            step["reason"] = "step_outside_usable_trace"
        else:
            safe[number] = (lo, hi)
    if not safe:
        return
    if not meta["target_frames"]:
        for number in safe:
            report["steps"][number - 1]["reason"] = "no_target_frame_track"
        return
    values = ", ".join(f"({number}, {lo}, {hi})" for number, (lo, hi) in safe.items())
    sql = STEP_SQL.format(windows=values, package=package, uid=int(uid))
    rows = _query(processor, trace, sql, STEP_FIELDS)
    if [row["step"] for row in rows] != list(safe):
        raise _error("query", "Trace Processor did not return the expected step totals.")
    for row in rows:
        number = row["step"]
        step = report["steps"][number - 1]
        if row["unusable"]:
            step["reason"] = "display_off_or_frame_data_incomplete"
        elif not row["presented"] and not row["missed"]:
            step.update(status="no_frames", reason=None)
        else:
            step.update(status="measured", reason=None, frames_presented=row["presented"],
                        frames_missed=row["missed"], missed_by_app=row["app_missed"],
                        missed_by_system=row["system_missed"], frames_with_unrecognized_labels=row["unrecognized_labels"],
                        longest_frame_ms=_ms(row["longest_ns"]))
        if row["covered_ns"] and not row["unusable"]:
            step["main_thread_ms"] = {key: _ms(row[column]) for key, column in (
                ("observed", "covered_ns"), ("running", "running_ns"), ("waiting_for_cpu", "runnable_ns"),
                ("blocked", "blocked_ns"), ("blocked_on_disk", "disk_ns"),
            )}


def _retrieve(phone: Phone, identity: DeviceIdentity, path: str, staging: Path, capture: Capture,
              report: dict[str, Any]) -> ValueError | None:
    """Finish the capture and verify transfer and deletion independently."""
    cleanup = report["capture"]
    problem = None
    try:
        code = capture.finish()
    except (OSError, subprocess.TimeoutExpired):
        code = None
    kind = capture.problem()
    if phone.hardware() != (identity.ro_serialno, identity.build_fingerprint):
        return _error("cleanup", "The selected phone could not be verified for trace cleanup.")
    if code != 0:
        # A transport error is not evidence that the phone-side command finished.
        if phone.sessions() != 0:
            return _error("cleanup", "The trace ending could not be confirmed for cleanup.")
        problem = (_error("storage", "The phone ran out of space for the trace.") if kind == "storage"
                   else _error("capture", "The phone did not confirm a successful trace capture."))
    cleanup["stopped"] = True
    try:
        if cleanup["copied"]:
            return problem
        if phone.absent(path):
            return problem or _error("empty", "The phone returned no trace file.")
        if phone.shell("test", "!", "-L", path).returncode:
            return _error("cleanup", "The trace path on the phone could not be verified.")
        size = phone.read("stat", "-c", "%s", path)
        if not re.fullmatch(r"[0-9]{1,10}", size) or int(size) > MAX_BYTES:
            return _error("copy", "The trace file size could not be read or exceeded the capture limit.")
        copied = phone.run(["pull", path, str(staging)], timeout=15)
        if copied.returncode or not staging.is_file() or staging.stat().st_size != int(size):
            if b"no space left" in copied.stderr.lower() or b"disk full" in copied.stderr.lower():
                return _error("storage", "Your computer ran out of space while copying the trace.")
            return _error("copy", "The trace could not be copied and verified on your computer.")
        cleanup["copied"] = True
        return problem
    finally:
        if phone.shell("test", "!", "-L", path).returncode == 0:
            phone.shell("rm", "-f", path)
            cleanup["remote_removed"] = phone.absent(path)


def _keep(staging: Path, output: Path) -> None:
    created = False
    try:
        descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
        created = True
        with os.fdopen(descriptor, "wb") as destination, staging.open("rb") as source:
            shutil.copyfileobj(source, destination)
    except (OSError, KeyboardInterrupt):
        if created:
            output.unlink(missing_ok=True)
        raise


def _capture_flow(phone: Phone, identity: DeviceIdentity, package: str, uid: int, version: int,
                  steps: list[dict[str, Any]], seconds: int, processor: str, output: Path | None,
                  report: dict[str, Any]) -> ValueError | None:
    # Load the step dispatcher before spending any of the capture time.
    from adapt_adb import cli_flow

    cli_flow._mcp_tools()
    cli_flow._agent_tools()
    path = f"/data/misc/perfetto-traces/adapt-flow-{uuid.uuid4().hex}.pftrace"
    if not phone.absent(path):
        raise _error("capture", "A new, private trace path could not be verified on the phone.")
    cancel, interrupted = threading.Event(), threading.Event()
    with (_interrupts(cancel, interrupted), tempfile.TemporaryDirectory(prefix="adapt-trace-") as temp,
          tempfile.TemporaryFile(dir=temp) as diagnostic):
        staging = Path(temp) / "capture.pftrace"
        capture = Capture(phone, path, seconds, diagnostic)
        report["capture"] = {"stopped": False, "copied": False, "remote_removed": False,
                             "kept": False, "local_removed": False}
        first = last = None
        windows: list[tuple[int, int]] = []
        problem: ValueError | None = None
        cleanup_error: ValueError | None = None
        evidence_allowed = False
        try:
            if phone.identity() != identity or phone.app_identity(package, identity.android_user) != (uid, version):
                raise _error("identity", "The phone or your app changed during preflight.")
            phone.screen()
            if phone.sessions():
                raise _error("busy", "Another tracing session is active on the phone.")
            if interrupted.is_set():
                raise KeyboardInterrupt
            deadline = time.monotonic() + seconds
            capture.start(package)
            if not capture.started(phone, interrupted):
                raise _error("capture", "Perfetto did not confirm that the capture started.")
            assert capture.proc is not None
            if phone.sessions() != 1 or capture.proc.poll() is not None:
                raise _error("busy", "The phone did not show exactly one active tracing session.")
            first = _clock(phone)
            try:
                _journey(phone, steps, deadline, cancel, windows, report)
            finally:
                last = _clock(phone)
                if phone.sessions() > 1:
                    raise _error("busy", "Another tracing session appeared during the flow.")
                phone.screen()
                if phone.identity() != identity or phone.app_identity(package, identity.android_user) != (uid, version):
                    raise _error("identity", "The phone or your app changed during the flow.")
                evidence_allowed = True
        except KeyboardInterrupt:
            interrupted.set()
        except ValueError as exc:
            problem = exc
        except OSError:
            problem = _error("capture", "The capture client could not be started or could not finish.")
        finally:
            if capture.proc is None:
                report.pop("capture")
            else:
                for _ in range(2):
                    try:
                        cleanup_error = _retrieve(phone, identity, path, staging, capture, report)
                        break
                    except KeyboardInterrupt:
                        interrupted.set()
                    except (OSError, ValueError):
                        cleanup_error = _error("cleanup", "The phone's trace cleanup could not be verified.")
                        break
        result = report.get("capture")
        if result is not None and result["remote_removed"] is False:
            result["remote_path"] = path
            report["cleanup_failure_id"] = "app.trace_cleanup"
            cleanup_error = _error("cleanup", "The phone's trace cleanup could not be verified.")
        if result is not None and result["copied"]:
            if output is not None:
                try:
                    _keep(staging, output)
                    result.update(kept=True, output=str(output))
                except OSError as exc:
                    if exc.errno == errno.ENOSPC:
                        cleanup_error = _error("storage", "Your computer ran out of space while saving the trace.")
                    else:
                        cleanup_error = _error("copy", "Your computer could not save the trace to the requested output.")
            if evidence_allowed and not interrupted.is_set() and cleanup_error is None:
                try:
                    _measure(report, staging, processor, uid, _clock_match(first, last), windows)
                except ValueError as exc:
                    problem = problem or exc
    if result is not None:
        result["local_removed"] = True
    if interrupted.is_set():
        raise KeyboardInterrupt
    return cleanup_error or problem


def trace_flow(serial: str, package: str, *, flow: Path, seconds: int = 10,
               output: Path | None = None, yes: bool = False) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": 1, "status": "unknown", "exit_code": 1, "steps": [],
        "clock": {"status": "unknown", "uncertainty_ms": None}, "note": NOTE,
    }
    acting = False
    try:
        validate_target(serial)
        package = dev.validate_package(package)
        report.update(package=package, requested_seconds=seconds)
        if type(seconds) is not int or not 3 <= seconds <= 30:
            raise _error("invalid", "Choose a capture duration from 3 to 30 seconds.")
        try:
            definition = load_flow_file(flow)
            steps = bind_flow(definition, device=serial)
        except FlowValidationError:
            raise _error("invalid", "The flow could not be validated for the selected phone.") from None
        if definition.package != package or any(
            step["args"].get("package", package) != package
            or step["tool"] == "app_open_link" and "package" not in step["args"]
            or step["tool"] == "key" and step["args"]["key"] == "POWER"
            for step in steps
        ):
            raise _error("invalid", "The disposable flow must declare and target your exact app and leave the screen on.")
        if output is not None:
            output = _validate_new_output_path(output)
        report["steps"] = [
            {"step": number, "tool": step["tool"], "status": "unknown", "reason": "step_not_measured",
             "flow_status": "not_run", "start_trace_ns": None, "end_trace_ns": None}
            for number, step in enumerate(steps, 1)
        ]
        locations = locate_tool(TOOL_CATALOG["perfetto"])["locations"]
        processor = next((item["path"] for item in locations if item["candidate"] == "trace_processor_shell"), None)
        if processor is None:
            raise _error("tool_missing", "Install Perfetto Trace Processor and add trace_processor_shell to your PATH.")
        adb = resolve_adb()
        if adb is None:
            raise tagged(ValueError("ADB is missing. Run adapt setup."), "adb.not_found")
        phone = Phone(serial, adb)
        identity = phone.identity()
        uid, version = phone.app_identity(package, identity.android_user)
        if phone.sessions():
            raise _error("busy", "Another tracing session is active on the phone.")
        phone.screen()
        scales = [phone.read("settings", "get", "global", key) for key in SCALES]
        if any(re.fullmatch(r"0(?:\.0+)?", scale) for scale in scales):
            report["animation_caveat"] = "At least one animation scale is off."
        elif not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", scale) for scale in scales):
            report["animation_caveat"] = "One or more animation scales could not be read."
        if not yes:
            report.update(status="preview", exit_code=0)
            return report
        acting = True
        manager = LeaseManager()
        manager.set_client("adapt app trace-flow")
        key = identity.ro_serialno
        try:
            if manager.acquire(key, call_s=120) is not None:
                raise tagged(ValueError("Another ADAPT session is using the selected phone."), "device.busy")
            with _device_lock(identity):
                error = _capture_flow(phone, identity, package, uid, version, steps, seconds, processor, output, report)
        finally:
            manager.release_all()
        if error:
            raise error
        found = {step["status"] for step in report["steps"]}
        if "measured" in found and "unknown" not in found:
            report.update(status="measured", exit_code=0)
        else:
            raise _error("frames", "At least one step has no usable frame evidence.")
    except KeyboardInterrupt:
        report.update(status="cancelled", exit_code=130, failure_id="app.trace_cancelled",
                      error="The trace run was cancelled.")
    except (ValueError, OSError, UnsafeAdbServerError, DevOptionsError, LeaseLockTimeout) as exc:
        failure_id = classify(exc)
        if isinstance(exc, (LeaseLockTimeout, DevOptionsError)) or failure_id == "internal.unclassified":
            failure_id = "app.trace_capture" if acting else "app.trace_identity"
        message = str(exc) if failure_id.startswith("app.trace_") and isinstance(exc, ValueError) else None
        if failure_id == "app.package_invalid":
            message = "Use an exact Android application ID."
        if isinstance(exc, AppEvidenceError):
            message = "Choose a new local output path in an existing directory."
        report.update(failure_id=failure_id, error=message or "The trace run could not proceed.")
        if not acting and failure_id not in {"app.trace_screen", "app.trace_service"}:
            report.update(status="refused", exit_code=2)
    return report


def _render(report: dict[str, Any]) -> str:
    lines = []
    if report["status"] == "preview":
        lines.append("Preflight passed. Review your disposable flow and add --yes to run it.")
    if report.get("error"):
        lines.append(report["error"])
    if caveat := report.get("animation_caveat"):
        lines.append(caveat)
    if capture := report.get("capture"):
        def ms(value: float | None) -> str:
            return "unknown" if value is None else f"{value:g} ms"

        lines.append(f"Clock uncertainty {ms(report['clock']['uncertainty_ms'])}.")
        for step in report["steps"]:
            title = f"Step {step['step']} ({step['tool']})"
            if step["status"] == "no_frames":
                lines.append(f"{title}: your app drew nothing.")
                continue
            if step["status"] != "measured":
                reason = (step["reason"] or "step_not_measured").replace("_", " ")
                lines.append(f"{title}: unknown ({reason}).")
                continue
            lines.append(f"{title}: {step['frames_presented']} frames presented, {step['frames_missed']} missed "
                         f"({step['missed_by_app']} by your app, {step['missed_by_system']} by Android), "
                         f"longest {ms(step['longest_frame_ms'])}.")
            thread = step.get("main_thread_ms", {})
            lines.append(f"  Main thread ran {ms(thread.get('running'))}, waited for a CPU "
                         f"{ms(thread.get('waiting_for_cpu'))}, was blocked {ms(thread.get('blocked'))}, "
                         f"and waited on disk {ms(thread.get('blocked_on_disk'))}.")
            if step["frames_with_unrecognized_labels"]:
                lines.append(f"  {step['frames_with_unrecognized_labels']} frames had unrecognized Android labels.")
        if capture["remote_removed"] is not None:
            lines.append("Phone trace removed." if capture["remote_removed"]
                         else f"Phone trace removal unconfirmed for {capture['remote_path']}.")
        lines.append(("Capture ended. " if capture["stopped"] else "Capture ending unconfirmed. ")
                     + ("Trace copy verified." if capture["copied"] else "Trace copy unconfirmed."))
        if capture["kept"]:
            lines.append(f"Trace kept at {capture['output']}. It may contain other apps' process names.")
        elif capture["local_removed"]:
            lines.append("Temporary files cleared from your computer.")
        if not capture["local_removed"]:
            lines.append("Removal of temporary files on your computer could not be verified.")
    lines.append(report["note"])
    return "\n".join(lines)


@dev.app_app.command("trace-flow")
def trace_flow_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact phone serial."),
    package: str = typer.Option(..., "--package", help="Exact Android application ID."),
    flow: Path = typer.Option(..., "--flow", help="Disposable flow file for your app."),  # noqa: B008
    seconds: int = typer.Option(10, "--seconds", help="Capture duration in seconds, from 3 to 30."),
    output: Path | None = typer.Option(None, "--output", help="Keep the raw trace at a new local path."),  # noqa: B008
    yes: bool = typer.Option(False, "--yes", help="Approve capturing and running the flow on your phone."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Show frame and main-thread evidence for the steps of an approved flow."""
    report = trace_flow(serial, package, flow=flow, seconds=seconds, output=output, yes=yes)
    context = FailureContext.from_runtime(command="app trace-flow")
    failure_id = report.pop("failure_id", None)
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        typer.echo(_render(report))
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
