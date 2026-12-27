"""Crash evidence, performance snapshots and bounded screen recording for one app or device.

Pure parsers operate on untrusted device text without side effects; collection functions
execute every ADB command through ADAPT's argument safety guard and shared-server preflight.
No Typer dependencies live here so both the CLI and MCP server can import this module.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any

from adapt_adb import safety
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.failure_report import tagged
from adapt_adb.progress import operation

CRASH_SCHEMA = "adapt.app.crash/1"
PERF_SCHEMA = "adapt.app.perf/1"
RESET_FRAMES_SCHEMA = "adapt.app.gfx_reset/1"
COLD_START_SCHEMA = "adapt.app.cold_start/1"
RECORD_SCHEMA = "adapt.record/1"

CRASH_KINDS = ("java_crash", "native_crash", "anr", "none_found", "unknown")
EXIT_INFO_MIN_SDK = 30
MAX_STACK_FRAMES = 30
DEFAULT_CRASH_LOG_LINES = 500
MAX_CRASH_LOG_LINES = 2000

MIN_RECORD_SECONDS = 1
MAX_RECORD_SECONDS = 60
DEFAULT_RECORD_SECONDS = 10
MIN_BIT_RATE = 100_000
MAX_BIT_RATE = 50_000_000
DEFAULT_BIT_RATE = 4_000_000

DEFAULT_ADB_TIMEOUT = 20
LAUNCH_TIMEOUT = 30
PULL_TIMEOUT = 60
CLEANUP_TIMEOUT = 10
MAX_DUMP_BYTES = 2 * 1024 * 1024

MAX_PROCESS_CHARS = 256
MAX_EXCEPTION_CHARS = 256
MAX_MESSAGE_CHARS = 400
MAX_FRAME_CHARS = 320

CRASH_CLAIM_BOUNDARY = (
    "Bounded snapshot of ApplicationExitInfo (Android 11+) and the crash logcat ring buffer. "
    "'none_found' means no matching crash or ANR was present in these retained buffers; it is "
    "never proof that nothing crashed (buffers rotate, ANRs on Android 10 have no exit-info "
    "record, and system or out-of-memory kills can omit crash-buffer entries)."
)
PERF_CLAIM_BOUNDARY = (
    "Point-in-time dumpsys gfxinfo and meminfo snapshot for a running process. Frame counters "
    "accumulate until reset or process exit; missing or unrecognized lines are null with a "
    "reason, never zero. Debuggable builds add runtime overhead and do not represent release "
    "performance."
)
RECORD_PRIVACY_NOTICE = (
    "Screen recordings can contain private content: notifications, lock-screen text, passwords, "
    "messages and data from any visible app on the display. Review the file locally before "
    "sharing or uploading."
)

CRASH_PRIVACY_NOTICE = (
    "Crash messages come from the app and can contain private content, such as account names, "
    "addresses, tokens or file paths. Review the report before sharing it."
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DENIED_RE = re.compile(r"permission deni|securityexception|not permitted|access denied", re.IGNORECASE)
_ADB_ERROR_RE = re.compile(r"(?:^|\n)\s*(?:error:|adb: error:|failure\s*\[)", re.IGNORECASE)

_THREADTIME_RE = re.compile(
    r"^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+(\d+)\s+([VDIWEF])\s+([^:]+?)\s*:\s?(.*)$"
)
_PROCESS_LINE_RE = re.compile(r"^Process:\s*([^\s,]+)(?:,\s*PID:\s*(\d+))?")
_JAVA_EXC_RE = re.compile(
    r"^(?:Caused by:\s+|Suppressed:\s+)?([A-Za-z_$][A-Za-z0-9_.$]*(?:Exception|Error|Throwable))(?::\s*(.*))?$"
)
_GENERIC_QUALIFIED_EXC_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_$]+)+)(?::\s*(.*))?$"
)
_JAVA_FRAME_RE = re.compile(r"^\s*at\s+(\S.*)$")
_JAVA_MORE_RE = re.compile(r"^\s*\.\.\.\s+\d+\s+more\s*$")

_NATIVE_HEADER_PROC_RE = re.compile(
    r"\bpid:\s*(\d+),\s*tid:\s*\d+.*?>>>\s*([^\s<]+)\s*<<<"
)
_NATIVE_CMDLINE_RE = re.compile(r"^Cmdline:\s*(\S+)\s*$")
_NATIVE_SIGNAL_RE = re.compile(r"^signal\s+(\d+)(?:\s*\(([A-Z0-9_+-]+)\))?,\s*(.*)$")
_NATIVE_CAUSE_RE = re.compile(r"^Cause:\s*(.+)$")
_NATIVE_ABORT_RE = re.compile(r"^Abort message:\s*(.+)$")
_NATIVE_FRAME_RE = re.compile(r"^\s*(#\d{2,3}\s+pc\s+[0-9a-fA-F]+\s+\S.*)$")

_ANR_START_RE = re.compile(r"^ANR in\s+([^\s(]+)")
_ANR_PID_RE = re.compile(r"^PID:\s*(\d+)\s*$")
_ANR_REASON_RE = re.compile(r"^Reason:\s*(.+)$")

_EXIT_BLOCK_RE = re.compile(r"ApplicationExitInfo #\d+:")
_EXIT_STAMP_FULL_RE = re.compile(r"timestamp=(\d{4})-(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})")
_EXIT_PID_RE = re.compile(r"\bpid=(\d+)")
_EXIT_REASON_RE = re.compile(r"\breason=(\d+)(?: \(([^)\n]*\)?)\))?")
_EXIT_DESC_RE = re.compile(r"description=(.*?)(?: state=\S*| trace=\S*|$)", re.MULTILINE)
_EXIT_PROC_RE = re.compile(r"\bprocess=(\S+)")
_EXIT_PERSIST_YEAR_RE = re.compile(r"Persistence Into Persistent Storage:\s*(\d{4})-")
_EXIT_REASON_NAMES = {
    0: "UNKNOWN", 1: "EXIT_SELF", 2: "SIGNALED", 3: "LOW_MEMORY", 4: "CRASH", 5: "CRASH_NATIVE",
    6: "ANR", 7: "INITIALIZATION_FAILURE", 8: "PERMISSION_CHANGE", 9: "EXCESSIVE_RESOURCE_USAGE",
    10: "USER_REQUESTED", 11: "USER_STOPPED", 12: "DEPENDENCY_DIED", 13: "OTHER", 14: "FREEZER",
    15: "PACKAGE_STATE_CHANGE", 16: "PACKAGE_UPDATED", 17: "MEMORY_LIMITER", 18: "ANOMALY",
}

_GFX_SECTION_RE = re.compile(r"^\*\*\s*Graphics info for pid\s+(\d+)\s+\[([^\]]+)\]\s*\*\*\s*$", re.MULTILINE)
_MEM_SECTION_RE = re.compile(r"^\*\*\s*MEMINFO in pid\s+(\d+)\s+\[([^\]]+)\]\s*\*\*\s*$", re.MULTILINE)
_NO_PROCESS_RE = re.compile(r"No process found for:\s*\S+", re.IGNORECASE)

_AM_KV_RE = re.compile(r"^\s*([A-Za-z]+):\s*(.*?)\s*$")
_AM_ERROR_RE = re.compile(r"^(?:Error\b|java\.[\w.]*Exception\b|android\.[\w.]*Exception\b|SecurityException\b).*", re.MULTILINE)
_LAUNCH_STATES = frozenset({"COLD", "WARM", "HOT", "RELAUNCH"})

_TEXT_DECODE: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"}


class AppEvidenceError(safety.AdaptError):
    """Raised when an app-evidence argument, device command or local file operation fails."""

    failure_id = "app.evidence_args_invalid"  # failure guidance class default


def clean_device_text(value: Any, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Strip ANSI escapes and control characters from untrusted device text and bound length."""
    raw = _ANSI_ESCAPE_RE.sub("", str(value or ""))
    cleaned = _CONTROL_RE.sub(" ", raw)
    collapsed = re.sub(r"\s+", " ", cleaned).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit]


def _validate_package(package: Any) -> str:
    if not safety.is_package_name(package):
        raise tagged(
            AppEvidenceError("Use an exact Android application ID such as com.example.app."),
            "app.package_invalid",
        )
    return str(package)


def _validate_since(since: str | None) -> str | None:
    if since is None:
        return None
    if not safety.is_log_mark(since):
        raise tagged(
            AppEvidenceError("`since` must be a device log mark in MM-DD HH:MM:SS.mmm form."),
            "logs.args_invalid",
        )
    return since


def _owns_process(process_name: str | None, package: str) -> bool:
    if not process_name:
        return False
    return process_name == package or process_name.startswith(f"{package}:")


def _is_java_app_frame(frame_text: str, package: str) -> bool:
    return frame_text.startswith(f"{package}.")


def _is_native_app_frame(frame_text: str, package: str) -> bool:
    pkg_escaped = re.escape(package)
    if re.search(rf"(?:^|/){pkg_escaped}(?:[-/!]|$)", frame_text):
        return True
    jni_pkg = re.escape(package.replace("_", "_1").replace(".", "_"))
    return re.search(rf"\bJava_{jni_pkg}_", frame_text) is not None


def _build_frame_list(
    raw_frames: list[str],
    package: str,
    *,
    native: bool,
    max_frames: int = MAX_STACK_FRAMES,
) -> tuple[list[dict[str, Any]], bool, str | None, int | None]:
    cap = max(1, min(int(max_frames), MAX_STACK_FRAMES))
    truncated = len(raw_frames) > cap
    kept = raw_frames[:cap]
    frames: list[dict[str, Any]] = []
    first_app_text: str | None = None
    first_app_index: int | None = None
    matcher = _is_native_app_frame if native else _is_java_app_frame

    for idx, raw in enumerate(kept):
        text = clean_device_text(raw, MAX_FRAME_CHARS)
        is_app = matcher(text, package)
        is_first = is_app and first_app_index is None
        if is_first:
            first_app_index = idx
            first_app_text = text
        frames.append(
            {
                "index": idx,
                "text": text,
                "is_app_frame": is_app,
                "is_first_app_frame": is_first,
            }
        )
    return frames, truncated, first_app_text, first_app_index


# ---------------------------------------------------------------------------
# Pure crash parsers
# ---------------------------------------------------------------------------

def _parse_one_exit_chunk(chunk: str, package: str) -> dict[str, Any] | None:
    # Loaded here: importing the MCP package would slow the start of every `adapt` command.
    from adapt_adb.mcp.agent_tools import parse_exit_info

    parsed = parse_exit_info(f"ApplicationExitInfo #0:{chunk}", package)
    if parsed is None:
        return None
    owner = _EXIT_PROC_RE.search(chunk[:4096])
    proc_raw = owner.group(1) if owner else package
    process = clean_device_text(proc_raw, MAX_PROCESS_CHARS)
    return {**parsed, "process": process}


def _mark_after_or_equal(stamp: str, since: str | None, *, record_year: int | None = None, ref_year: int | None = None) -> bool:
    if since is None:
        return True
    if record_year is not None and ref_year is not None and record_year < ref_year:
        # A record from an earlier calendar year whose MM-DD sorts at or after `since`
        # (for example 2025-12-30 when `since` is 01-02 in 2026) predates `since`.
        if stamp >= since:
            return False
    return stamp >= since


def parse_exit_info_records(
    dump: str,
    package: str,
    *,
    since: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Parse `dumpsys activity exit-info` by reusing `parse_exit_info` per block.

    Returns `(latest_incident, latest_any_exit)` after `since` filtering, where
    `latest_incident` only considers `CRASH`, `CRASH_NATIVE` and `ANR` records.
    """
    _validate_package(package)
    _validate_since(since)

    chunks = _EXIT_BLOCK_RE.split(dump or "")[1:]
    records: list[dict[str, Any]] = []
    for chunk in chunks[:64]:
        rec = _parse_one_exit_chunk(chunk, package)
        if rec is not None:
            records.append(rec)

    if not records:
        return None, None

    persist_match = _EXIT_PERSIST_YEAR_RE.search(dump or "")
    ref_year = max(
        [r["year"] for r in records] + ([int(persist_match.group(1))] if persist_match else [])
    )

    filtered = [
        r for r in records
        if _mark_after_or_equal(r["at"], since, record_year=r["year"], ref_year=ref_year)
    ]
    filtered.sort(key=lambda r: (r["year"], r["at"]))
    latest_any = filtered[-1] if filtered else None

    incidents = [r for r in filtered if r.get("crash") or r.get("anr")]
    latest_incident = incidents[-1] if incidents else None
    return latest_incident, latest_any


def parse_crash_logcat(
    text: str,
    package: str,
    *,
    since: str | None = None,
    max_frames: int = MAX_STACK_FRAMES,
) -> dict[str, Any] | None:
    """Extract the most recent crash or ANR for `package` from `logcat -v threadtime` text."""
    _validate_package(package)
    _validate_since(since)

    java_active: dict[tuple[str, str], dict[str, Any]] = {}
    native_active: dict[tuple[str, str], dict[str, Any]] = {}
    anr_active: dict[tuple[str, str], dict[str, Any]] = {}
    events: list[dict[str, Any]] = []

    def finalize_java(entry: dict[str, Any]) -> None:
        if not _owns_process(entry.get("process"), package):
            return
        if not _mark_after_or_equal(entry["time"], since):
            return
        frames, truncated, first_app, first_idx = _build_frame_list(
            entry["raw_frames"], package, native=False, max_frames=max_frames
        )
        msg_parts = [p for p in entry["message_parts"] if p]
        msg = clean_device_text(" ".join(msg_parts), MAX_MESSAGE_CHARS) if msg_parts else None
        events.append(
            {
                "kind": "java_crash",
                "time": entry["time"],
                "process": clean_device_text(entry["process"], MAX_PROCESS_CHARS),
                "pid": entry["pid"],
                "exception_class": entry["exception_class"],
                "message": msg or None,
                "frames": frames,
                "frames_truncated": truncated,
                "first_app_frame": first_app,
                "first_app_frame_index": first_idx,
                "order": entry["order"],
            }
        )

    def finalize_native(entry: dict[str, Any]) -> None:
        if not _owns_process(entry.get("process"), package):
            return
        if not _mark_after_or_equal(entry["time"], since):
            return
        frames, truncated, first_app, first_idx = _build_frame_list(
            entry["raw_frames"], package, native=True, max_frames=max_frames
        )
        details: list[str] = []
        if entry["signal_detail"]:
            details.append(entry["signal_detail"])
        if entry["cause"]:
            details.append(f"Cause: {entry['cause']}")
        if entry["abort_message"]:
            details.append(f"Abort message: {entry['abort_message']}")
        msg = clean_device_text("; ".join(details), MAX_MESSAGE_CHARS) if details else None
        events.append(
            {
                "kind": "native_crash",
                "time": entry["time"],
                "process": clean_device_text(entry["process"], MAX_PROCESS_CHARS),
                "pid": entry["pid"],
                "exception_class": entry["signal_name"],
                "message": msg or None,
                "frames": frames,
                "frames_truncated": truncated,
                "first_app_frame": first_app,
                "first_app_frame_index": first_idx,
                "order": entry["order"],
            }
        )

    def finalize_anr(entry: dict[str, Any]) -> None:
        if not _owns_process(entry.get("process"), package):
            return
        if not _mark_after_or_equal(entry["time"], since):
            return
        msg = clean_device_text(entry["reason"], MAX_MESSAGE_CHARS) if entry["reason"] else None
        events.append(
            {
                "kind": "anr",
                "time": entry["time"],
                "process": clean_device_text(entry["process"], MAX_PROCESS_CHARS),
                "pid": entry["pid"],
                "exception_class": None,
                "message": msg or None,
                "frames": [],
                "frames_truncated": False,
                "first_app_frame": None,
                "first_app_frame_index": None,
                "order": entry["order"],
            }
        )

    for order, raw_line in enumerate((text or "").splitlines()):
        if raw_line.startswith("--------- beginning of "):
            continue
        match = _THREADTIME_RE.match(raw_line)
        if not match:
            continue
        stamp, log_pid, log_tid, _level, raw_tag, payload = match.groups()
        tag = raw_tag.strip()
        key = (log_pid, log_tid)

        if tag == "AndroidRuntime":
            stripped = payload.strip()
            if stripped.startswith("FATAL EXCEPTION:"):
                prev = java_active.pop(key, None)
                if prev is not None:
                    finalize_java(prev)
                java_active[key] = {
                    "time": stamp,
                    "pid": int(log_pid) if log_pid.isdigit() else None,
                    "process": None,
                    "exception_class": None,
                    "message_parts": [],
                    "raw_frames": [],
                    "saw_frames": False,
                    "order": order,
                }
                continue
            current = java_active.get(key)
            if current is None:
                continue
            proc_match = _PROCESS_LINE_RE.match(stripped)
            if proc_match and current["process"] is None:
                current["process"] = proc_match.group(1)
                if proc_match.group(2) and proc_match.group(2).isdigit():
                    current["pid"] = int(proc_match.group(2))
                continue
            frame_match = _JAVA_FRAME_RE.match(payload)
            if frame_match:
                current["saw_frames"] = True
                if len(current["raw_frames"]) < MAX_STACK_FRAMES + 5:
                    current["raw_frames"].append(frame_match.group(1))
                continue
            if _JAVA_MORE_RE.match(payload):
                current["saw_frames"] = True
                continue
            if stripped.startswith(("Caused by:", "Suppressed:")):
                current["saw_frames"] = True
                continue
            if current["exception_class"] is None:
                exc_match = _JAVA_EXC_RE.match(stripped) or _GENERIC_QUALIFIED_EXC_RE.match(stripped)
                if exc_match:
                    current["exception_class"] = clean_device_text(exc_match.group(1), MAX_EXCEPTION_CHARS)
                    if exc_match.group(2):
                        current["message_parts"].append(exc_match.group(2))
                    continue
            if current["exception_class"] is not None and not current["saw_frames"] and stripped:
                if len(current["message_parts"]) < 4:
                    current["message_parts"].append(stripped)
            continue

        if tag in {"DEBUG", "crash_dump64", "crash_dump32"}:
            stripped = payload.strip()
            if stripped.startswith("*** *** ***"):
                prev = native_active.pop(key, None)
                if prev is not None:
                    finalize_native(prev)
                native_active[key] = {
                    "time": stamp,
                    "pid": None,
                    "process": None,
                    "signal_name": None,
                    "signal_detail": None,
                    "cause": None,
                    "abort_message": None,
                    "raw_frames": [],
                    "order": order,
                }
                continue
            current = native_active.get(key)
            if current is None:
                continue
            cmd_match = _NATIVE_CMDLINE_RE.match(stripped)
            if cmd_match and current["process"] is None:
                current["process"] = cmd_match.group(1)
                continue
            proc_match = _NATIVE_HEADER_PROC_RE.search(stripped)
            if proc_match:
                current["pid"] = int(proc_match.group(1))
                current["process"] = proc_match.group(2)
                continue
            sig_match = _NATIVE_SIGNAL_RE.match(stripped)
            if sig_match and current["signal_name"] is None:
                sig_num, sig_code, rest = sig_match.groups()
                current["signal_name"] = clean_device_text(sig_code or f"signal_{sig_num}", MAX_EXCEPTION_CHARS)
                label = f"signal {sig_num} ({sig_code})" if sig_code else f"signal {sig_num}"
                current["signal_detail"] = f"{label}, {rest}" if rest else label
                continue
            cause_match = _NATIVE_CAUSE_RE.match(stripped)
            if cause_match and current["cause"] is None:
                current["cause"] = cause_match.group(1)
                continue
            abort_match = _NATIVE_ABORT_RE.match(stripped)
            if abort_match and current["abort_message"] is None:
                current["abort_message"] = abort_match.group(1).strip("'")
                continue
            nframe_match = _NATIVE_FRAME_RE.match(payload)
            if nframe_match:
                if len(current["raw_frames"]) < MAX_STACK_FRAMES + 5:
                    current["raw_frames"].append(nframe_match.group(1))
            continue

        if tag == "ActivityManager":
            stripped = payload.strip()
            anr_match = _ANR_START_RE.match(stripped)
            if anr_match:
                prev = anr_active.pop(key, None)
                if prev is not None:
                    finalize_anr(prev)
                anr_active[key] = {
                    "time": stamp,
                    "process": anr_match.group(1),
                    "pid": None,
                    "reason": None,
                    "order": order,
                }
                continue
            current = anr_active.get(key)
            if current is not None:
                pid_match = _ANR_PID_RE.match(stripped)
                if pid_match:
                    current["pid"] = int(pid_match.group(1))
                    continue
                reason_match = _ANR_REASON_RE.match(stripped)
                if reason_match and current["reason"] is None:
                    current["reason"] = reason_match.group(1)
                    continue

    for entry in java_active.values():
        finalize_java(entry)
    for entry in native_active.values():
        finalize_native(entry)
    for entry in anr_active.values():
        finalize_anr(entry)

    if not events:
        return None
    events.sort(key=lambda e: (e["time"], e["order"]))
    winner = dict(events[-1])
    winner.pop("order", None)
    return winner


def _mark_to_seconds_in_year(mark: str) -> float | None:
    match = re.fullmatch(r"(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})\.(\d{3})", mark)
    if not match:
        return None
    month, day, hour, minute, sec, ms = (int(g) for g in match.groups())
    approx_days = (month - 1) * 31 + day
    return approx_days * 86400 + hour * 3600 + minute * 60 + sec + ms / 1000.0


def _exit_reason_to_kind(reason: str) -> str:
    if reason == "CRASH":
        return "java_crash"
    if reason == "CRASH_NATIVE":
        return "native_crash"
    if reason == "ANR":
        return "anr"
    return "unknown"


def _public_exit_info(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {k: v for k, v in record.items() if k != "year"}


def _same_incident(exit_inc: dict[str, Any], log_ev: dict[str, Any]) -> bool:
    if exit_inc.get("pid") and log_ev.get("pid") and exit_inc["pid"] == log_ev["pid"]:
        return _exit_reason_to_kind(exit_inc["reason"]) == log_ev["kind"]
    if _exit_reason_to_kind(exit_inc["reason"]) != log_ev["kind"]:
        return False
    t1 = _mark_to_seconds_in_year(exit_inc["at"])
    t2 = _mark_to_seconds_in_year(log_ev["time"])
    return t1 is not None and t2 is not None and abs(t1 - t2) <= 30.0


# ---------------------------------------------------------------------------
# Pure performance parsers
# ---------------------------------------------------------------------------

def _select_process_section(
    text: str,
    header_re: re.Pattern[str],
    package: str | None,
) -> tuple[str | None, int | None, str | None]:
    """Select the single matching process block from a `dumpsys` output.

    Returns `(section_text, pid, error_reason)`.
    """
    if not text or not text.strip():
        return None, None, "empty_output"
    if _NO_PROCESS_RE.search(text):
        return None, None, "app_not_running"

    headers = list(header_re.finditer(text))
    if not headers:
        return text, None, None

    sections: list[tuple[int, str, str]] = []
    for idx, match in enumerate(headers):
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        pid = int(match.group(1))
        proc = match.group(2).strip()
        sections.append((pid, proc, text[match.end():end]))

    if package is not None:
        exact = [s for s in sections if s[1] == package]
        if len(exact) == 1:
            return exact[0][2], exact[0][0], None
        if len(exact) > 1:
            return None, None, "ambiguous_multiple_processes"
        sub = [s for s in sections if s[1].startswith(f"{package}:")]
        if len(sub) == 1:
            return sub[0][2], sub[0][0], None
        if len(sub) > 1:
            return None, None, "ambiguous_multiple_processes"
        return None, None, "package_section_not_found"

    if len(sections) == 1:
        return sections[0][2], sections[0][0], None
    return None, None, "ambiguous_multiple_processes"


def parse_gfxinfo(text: str, package: str | None = None) -> dict[str, Any]:
    """Parse `dumpsys gfxinfo PACKAGE` frame counters and percentiles without guessing."""
    if package is not None:
        _validate_package(package)

    metric_keys = (
        "total_frames",
        "janky_frames",
        "janky_percent",
        "p50_ms",
        "p90_ms",
        "p95_ms",
        "p99_ms",
    )
    empty_metrics: dict[str, Any] = {k: None for k in metric_keys}

    section, pid, err_reason = _select_process_section(text or "", _GFX_SECTION_RE, package)
    if section is None:
        reason = err_reason or "unavailable"
        return {
            "status": "unavailable",
            "reason": reason,
            "pid": pid,
            **empty_metrics,
            "missing_reasons": {k: reason for k in metric_keys},
        }

    values: dict[str, Any] = dict(empty_metrics)
    missing: dict[str, str] = {}
    seen_labels: set[str] = set()
    saw_any_gfx_label = False

    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("Total frames rendered:"):
            saw_any_gfx_label = True
            if "total_frames" in seen_labels:
                values["total_frames"] = None
                missing["total_frames"] = "duplicate_line"
                continue
            seen_labels.add("total_frames")
            m = re.fullmatch(r"Total frames rendered:\s*(\d+)", line)
            if m and len(m.group(1)) <= 12:
                values["total_frames"] = int(m.group(1))
            else:
                missing["total_frames"] = "malformed_line"
            continue

        if line.startswith("Janky frames:") and not line.startswith("Janky frames ("):
            saw_any_gfx_label = True
            if "janky_frames" in seen_labels:
                values["janky_frames"] = None
                values["janky_percent"] = None
                missing["janky_frames"] = "duplicate_line"
                missing["janky_percent"] = "duplicate_line"
                continue
            seen_labels.add("janky_frames")
            m = re.fullmatch(r"Janky frames:\s*(\d+)\s*\(([^)]+)\)", line)
            if not m or len(m.group(1)) > 12:
                missing["janky_frames"] = "malformed_line"
                missing["janky_percent"] = "malformed_line"
                continue
            values["janky_frames"] = int(m.group(1))
            pct_raw = m.group(2).strip()
            pct_match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)%", pct_raw)
            if pct_match:
                pct_val = float(pct_match.group(1))
                if 0.0 <= pct_val <= 100.0:
                    values["janky_percent"] = pct_val
                else:
                    missing["janky_percent"] = "out_of_range"
            else:
                missing["janky_percent"] = "unrecognized_percent"
            continue

        pct_label = re.match(r"^(50|90|95|99)th percentile:(.*)$", line)
        if pct_label:
            saw_any_gfx_label = True
            field = f"p{pct_label.group(1)}_ms"
            if field in seen_labels:
                values[field] = None
                missing[field] = "duplicate_line"
                continue
            seen_labels.add(field)
            rest = pct_label.group(2).strip()
            val_match = re.fullmatch(r"(\d+)\s*ms", rest)
            if val_match and len(val_match.group(1)) <= 9:
                values[field] = int(val_match.group(1))
            else:
                missing[field] = "malformed_line"

    if not saw_any_gfx_label:
        reason = "no_frame_stats" if pid is not None else "unrecognized_output"
        return {
            "status": "unavailable",
            "reason": reason,
            "pid": pid,
            **empty_metrics,
            "missing_reasons": {k: reason for k in metric_keys},
        }

    for k in metric_keys:
        if values[k] is None and k not in missing:
            missing[k] = "zero_frames_rendered" if values["total_frames"] == 0 else "missing_line"

    observed_count = sum(1 for k in metric_keys if values[k] is not None)
    if observed_count == len(metric_keys):
        status, reason = "observed", None
    elif observed_count == 0:
        status, reason = "unavailable", "missing_or_malformed_fields"
    else:
        status = "partial"
        reason = "zero_frames_rendered" if values["total_frames"] == 0 and all(
            v in {"zero_frames_rendered", "unrecognized_percent"} for v in missing.values()
        ) else "missing_or_malformed_fields"

    return {
        "status": status,
        "reason": reason,
        "pid": pid,
        **values,
        "missing_reasons": missing,
    }


def parse_meminfo(text: str, package: str | None = None) -> dict[str, Any]:
    """Parse `dumpsys meminfo PACKAGE` App Summary PSS fields (in KB) without guessing."""
    if package is not None:
        _validate_package(package)

    metric_keys = ("total_pss_kb", "java_heap_kb", "native_heap_kb", "graphics_kb", "private_dirty_kb")
    empty_metrics: dict[str, Any] = {k: None for k in metric_keys}

    section, pid, err_reason = _select_process_section(text or "", _MEM_SECTION_RE, package)
    if section is None:
        reason = err_reason or "unavailable"
        return {
            "status": "unavailable",
            "reason": reason,
            "pid": pid,
            **empty_metrics,
            "missing_reasons": {k: reason for k in metric_keys},
        }

    summary_match = re.search(r"^\s*App Summary\s*$", section, re.MULTILINE)
    if summary_match is None:
        reason = "missing_app_summary"
        return {
            "status": "unavailable",
            "reason": reason,
            "pid": pid,
            **empty_metrics,
            "missing_reasons": {k: reason for k in metric_keys},
        }

    # The detailed table labels its first two columns Pss Total and Private Dirty.
    # Only accept that known header and a single numeric TOTAL row before App Summary.
    detailed = section[:summary_match.start()]
    dirty = None
    dirty_reason = "missing_line"
    if re.search(r"(?m)^\s*Pss\s+Private\s+Private\s+", detailed) and re.search(
        r"(?m)^\s*Total\s+Dirty\s+Clean\s+", detailed
    ):
        totals = re.findall(r"(?m)^\s*TOTAL\s+([^\r\n]+)$", detailed)
        if len(totals) == 1:
            fields = totals[0].split()
            if len(fields) >= 3 and all(re.fullmatch(r"[0-9]{1,12}", x) for x in fields):
                dirty, dirty_reason = int(fields[1]), None
            else:
                dirty_reason = "malformed_line"
        elif len(totals) > 1:
            dirty_reason = "duplicate_line"

    after_summary = section[summary_match.end():]
    end_match = re.search(
        r"^\s*(?:Objects|Native Allocations|SQL|DATABASES|Asset Allocations)\s*$",
        after_summary,
        re.MULTILINE,
    )
    summary_block = after_summary[:end_match.start()] if end_match else after_summary

    values: dict[str, Any] = dict(empty_metrics)
    missing: dict[str, str] = {}
    values["private_dirty_kb"] = dirty
    if dirty_reason:
        missing["private_dirty_kb"] = dirty_reason
    seen: set[str] = set()

    # In AOSP's App Summary table, Pss(KB) sits within 1..15 spaces of `:`, while an omitted
    # Pss(KB) column with an Rss(KB) value (such as `Unknown:`) leaves 20+ spaces after `:`.
    row_specs = (
        ("Java Heap", "java_heap_kb", re.compile(r"^Java Heap:[ ]{1,15}(\d+)(?:[ ]+\d+)?\s*$")),
        ("Native Heap", "native_heap_kb", re.compile(r"^Native Heap:[ ]{1,15}(\d+)(?:[ ]+\d+)?\s*$")),
        ("Graphics", "graphics_kb", re.compile(r"^Graphics:[ ]{1,15}(\d+)(?:[ ]+\d+)?\s*$")),
    )

    for raw_line in summary_block.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        matched_row = False
        for label, field, pattern in row_specs:
            if stripped.startswith(f"{label}:"):
                matched_row = True
                if field in seen:
                    values[field] = None
                    missing[field] = "duplicate_line"
                    break
                seen.add(field)
                m = pattern.match(stripped)
                if m and len(m.group(1)) <= 12:
                    values[field] = int(m.group(1))
                else:
                    missing[field] = "malformed_line"
                break
        if matched_row:
            continue

        if stripped.startswith(("TOTAL PSS:", "TOTAL:")):
            if "total_pss_kb" in seen:
                values["total_pss_kb"] = None
                missing["total_pss_kb"] = "duplicate_line"
                continue
            seen.add("total_pss_kb")
            m = re.match(r"^TOTAL(?: PSS)?:[ ]{1,15}(\d+)(?:\s+TOTAL\b.*|\s*)$", stripped)
            if m and len(m.group(1)) <= 12:
                values["total_pss_kb"] = int(m.group(1))
            else:
                missing["total_pss_kb"] = "malformed_line"

    for k in metric_keys:
        if values[k] is None and k not in missing:
            missing[k] = "missing_line"

    observed_count = sum(1 for k in metric_keys if values[k] is not None)
    if observed_count == len(metric_keys):
        status, reason = "observed", None
    elif observed_count == 0:
        status, reason = "unavailable", "missing_or_malformed_fields"
    else:
        status, reason = "partial", "missing_or_malformed_fields"

    return {
        "status": status,
        "reason": reason,
        "pid": pid,
        **values,
        "missing_reasons": missing,
    }


def parse_start_time(text: str) -> dict[str, Any]:
    """Parse `am start -W` timing output (`ThisTime`, `TotalTime`, `WaitTime`, `LaunchState`)."""
    raw = text or ""
    error_match = _AM_ERROR_RE.search(raw)
    error_text = clean_device_text(error_match.group(0), 240) if error_match else None

    fields: dict[str, str] = {}
    duplicates: set[str] = set()
    for line in raw.splitlines():
        kv = _AM_KV_RE.match(line)
        if not kv:
            continue
        key, val = kv.group(1), kv.group(2)
        if key in {"Status", "LaunchState", "Activity", "ThisTime", "TotalTime", "WaitTime"}:
            if key in fields:
                duplicates.add(key)
            fields[key] = val

    missing: dict[str, str] = {}
    time_values: dict[str, int | None] = {
        "this_time_ms": None,
        "total_time_ms": None,
        "wait_time_ms": None,
    }
    for raw_key, out_key in (
        ("ThisTime", "this_time_ms"),
        ("TotalTime", "total_time_ms"),
        ("WaitTime", "wait_time_ms"),
    ):
        if raw_key in duplicates:
            missing[out_key] = "duplicate_line"
        elif raw_key not in fields:
            missing[out_key] = "missing_line"
        elif fields[raw_key].isdigit() and len(fields[raw_key]) <= 9:
            time_values[out_key] = int(fields[raw_key])
        else:
            missing[out_key] = "malformed_line"

    launch_state: str | None = None
    if "LaunchState" in duplicates:
        missing["launch_state"] = "duplicate_line"
    elif "LaunchState" not in fields:
        missing["launch_state"] = "missing_line"
    elif fields["LaunchState"] in _LAUNCH_STATES:
        launch_state = fields["LaunchState"]
    else:
        missing["launch_state"] = "unrecognized_launch_state"

    activity_raw = fields.get("Activity")
    activity = activity_raw if safety.is_component_name(activity_raw) else None
    status_val = clean_device_text(fields["Status"], 40) if "Status" in fields else None

    ok = (
        error_text is None
        and status_val == "ok"
        and time_values["total_time_ms"] is not None
        and time_values["wait_time_ms"] is not None
    )
    reason: str | None = None
    if not ok:
        if error_text is not None:
            reason = "launch_error"
        elif status_val not in (None, "ok"):
            reason = "status_not_ok"
        elif not raw.strip():
            reason = "empty_output"
        else:
            reason = "missing_or_malformed_fields"
    elif missing:
        reason = "partial_fields"

    return {
        "ok": ok,
        "status": status_val,
        "launch_state": launch_state,
        "activity": activity,
        **time_values,
        "error": error_text,
        "reason": reason,
        "missing_reasons": missing,
    }


def has_ftyp_header(data: bytes) -> bool:
    """Return True when `data` begins with an ISO BMFF / MP4 `ftyp` box header."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return False
    box_size = int.from_bytes(data[0:4], "big")
    if data[4:8] != b"ftyp":
        return False
    return box_size == 1 or box_size >= 8


# ---------------------------------------------------------------------------
# Guarded ADB execution
# ---------------------------------------------------------------------------

def _refusal_text(args: list[str], stdout: str) -> str:
    """The part of stdout where the phone itself would report a refusal.

    Logs and dumps quote what apps reported, so an app that crashed with a SecurityException must
    not look like a phone that refused the command.
    """
    if "logcat" in args[:1]:
        return ""
    if "dumpsys" in args[:2]:
        return stdout.lstrip().partition("\n")[0][:400]
    return stdout[:4096]


def _guard_and_run(
    adb_path: Path,
    serial: str,
    args: list[str],
    *,
    runner: Any,
    timeout: int,
    preflight_checked: list[bool],
) -> dict[str, Any]:
    """Validate `serial` and `args`, run preflight when using `subprocess.run`, and capture output."""
    target = validate_target(serial)
    adb_args = ["-s", target, *[str(a) for a in args]]
    try:
        validated = safety.validate_adb_args(adb_args)
    except safety.SafetyError as exc:
        if getattr(exc, "failure_id", None) is None:
            tagged(exc, "input.adb_args_refused")
        raise

    if runner is subprocess.run and not preflight_checked[0]:
        preflight_adb_server(adb_path, validated)
        preflight_checked[0] = True

    full_argv = [str(adb_path), *validated]
    try:
        proc = runner(
            full_argv,
            capture_output=True,
            check=False,
            timeout=timeout,
            **_TEXT_DECODE,
        )
    except (safety.SafetyError, UnsafeAdbServerError):
        raise
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "stdout": "", "stderr": "", "returncode": None}
    except OSError as exc:
        raise tagged(AppEvidenceError("Could not start adb."), "adb.exec_failed") from exc

    stdout = proc.stdout if isinstance(proc.stdout, str) else (proc.stdout or b"").decode("utf-8", "replace")
    stderr = proc.stderr if isinstance(proc.stderr, str) else (proc.stderr or b"").decode("utf-8", "replace")
    if _DENIED_RE.search(f"{stderr}\n{_refusal_text(args, stdout)}"):
        return {"status": "denied", "stdout": "", "stderr": clean_device_text(stderr, 240), "returncode": proc.returncode}
    if proc.returncode != 0 or _ADB_ERROR_RE.search(stderr):
        return {
            "status": "failed",
            "stdout": stdout[:MAX_DUMP_BYTES],
            "stderr": clean_device_text(stderr or stdout, 240),
            "returncode": proc.returncode,
        }
    if len(stdout.encode("utf-8", errors="replace")) > MAX_DUMP_BYTES:
        return {"status": "too_large", "stdout": "", "stderr": "", "returncode": proc.returncode}
    return {"status": "observed", "stdout": stdout, "stderr": clean_device_text(stderr, 240), "returncode": 0}


# ---------------------------------------------------------------------------
# Collection functions
# ---------------------------------------------------------------------------

@operation("Collecting app crash evidence")
def crash_report(
    adb_path: Path,
    serial: str,
    package: str,
    *,
    since: str | None = None,
    max_lines: int = DEFAULT_CRASH_LOG_LINES,
    runner: Any = subprocess.run,
    timeout: int = DEFAULT_ADB_TIMEOUT,
) -> dict[str, Any]:
    """Combine `dumpsys activity exit-info` (Android 11+) and bounded `logcat -b crash` for `package`."""
    _validate_package(package)
    target = validate_target(serial)
    _validate_since(since)
    if type(max_lines) is not int or not 1 <= max_lines <= MAX_CRASH_LOG_LINES:
        raise tagged(
            AppEvidenceError(f"`max_lines` must be an integer from 1 to {MAX_CRASH_LOG_LINES}."),
            "logs.args_invalid",
        )
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise tagged(AppEvidenceError("`timeout` must be an integer from 1 to 120 seconds."), "logs.args_invalid")

    checked = [False]
    sources: dict[str, str] = {}

    sdk_res = _guard_and_run(
        adb_path, target, ["shell", "getprop", "ro.build.version.sdk"],
        runner=runner, timeout=timeout, preflight_checked=checked,
    )
    sdk_raw = sdk_res["stdout"].strip() if sdk_res["status"] == "observed" else ""
    sdk = int(sdk_raw) if re.fullmatch(r"[0-9]{1,3}", sdk_raw) else None

    exit_incident: dict[str, Any] | None = None
    exit_any: dict[str, Any] | None = None
    if sdk is not None and sdk < EXIT_INFO_MIN_SDK:
        sources["exit_info"] = "needs_api_30"
    else:
        exit_res = _guard_and_run(
            adb_path, target, ["shell", "dumpsys", "activity", "exit-info", package],
            runner=runner, timeout=timeout, preflight_checked=checked,
        )
        if exit_res["status"] == "observed" and "unknown command" not in exit_res["stdout"][:200].lower():
            exit_incident, exit_any = parse_exit_info_records(exit_res["stdout"], package, since=since)
            sources["exit_info"] = "observed" if exit_any is not None else "no_record"
        elif "unknown command" in (exit_res["stdout"] + exit_res["stderr"]).lower():
            sources["exit_info"] = "needs_api_30"
        else:
            sources["exit_info"] = exit_res["status"]

    log_res = _guard_and_run(
        adb_path,
        target,
        ["logcat", "-d", "-b", "crash", "-v", "threadtime", "-t", str(max_lines)],
        runner=runner,
        timeout=timeout,
        preflight_checked=checked,
    )
    log_event: dict[str, Any] | None = None
    if log_res["status"] == "observed":
        log_event = parse_crash_logcat(log_res["stdout"], package, since=since)
        has_content = any(
            ln.strip() and not ln.startswith("--------- beginning of ")
            for ln in log_res["stdout"].splitlines()
        )
        sources["logcat_crash"] = "observed" if has_content else "empty"
    else:
        sources["logcat_crash"] = log_res["status"]

    kind = "unknown"
    event_time: str | None = None
    process: str | None = None
    pid: int | None = None
    exception_class: str | None = None
    message: str | None = None
    frames: list[dict[str, Any]] = []
    frames_truncated = False
    first_app_frame: str | None = None
    first_app_frame_index: int | None = None

    if exit_incident is not None and log_event is not None:
        if _same_incident(exit_incident, log_event):
            kind = log_event["kind"]
            event_time = log_event["time"]
            process = log_event["process"] or exit_incident.get("process")
            pid = log_event["pid"] or exit_incident.get("pid")
            exception_class = log_event["exception_class"]
            desc = exit_incident.get("description") or None
            if desc == "null":
                desc = None
            message = log_event["message"] or desc
            frames = log_event["frames"]
            frames_truncated = log_event["frames_truncated"]
            first_app_frame = log_event["first_app_frame"]
            first_app_frame_index = log_event["first_app_frame_index"]
        elif exit_incident["at"] > log_event["time"]:
            kind = _exit_reason_to_kind(exit_incident["reason"])
            event_time = exit_incident["at"]
            process = exit_incident.get("process") or package
            pid = exit_incident.get("pid")
            desc = exit_incident.get("description") or None
            message = None if desc in (None, "", "null") else desc
        else:
            kind = log_event["kind"]
            event_time = log_event["time"]
            process = log_event["process"]
            pid = log_event["pid"]
            exception_class = log_event["exception_class"]
            message = log_event["message"]
            frames = log_event["frames"]
            frames_truncated = log_event["frames_truncated"]
            first_app_frame = log_event["first_app_frame"]
            first_app_frame_index = log_event["first_app_frame_index"]
    elif log_event is not None:
        kind = log_event["kind"]
        event_time = log_event["time"]
        process = log_event["process"]
        pid = log_event["pid"]
        exception_class = log_event["exception_class"]
        message = log_event["message"]
        frames = log_event["frames"]
        frames_truncated = log_event["frames_truncated"]
        first_app_frame = log_event["first_app_frame"]
        first_app_frame_index = log_event["first_app_frame_index"]
    elif exit_incident is not None:
        kind = _exit_reason_to_kind(exit_incident["reason"])
        event_time = exit_incident["at"]
        process = exit_incident.get("process") or package
        pid = exit_incident.get("pid")
        desc = exit_incident.get("description") or None
        message = None if desc in (None, "", "null") else desc
    else:
        log_ok = sources["logcat_crash"] in {"observed", "empty"}
        exit_ok = sources["exit_info"] in {"observed", "no_record", "needs_api_30"}
        kind = "none_found" if (log_ok and exit_ok) else "unknown"

    return {
        "schema": CRASH_SCHEMA,
        "device": target,
        "package": package,
        "api_level": sdk,
        "since": since,
        "kind": kind,
        "time": event_time,
        "process": process,
        "pid": pid,
        "exception_class": exception_class,
        "message": message,
        "frames": frames,
        "frames_truncated": frames_truncated,
        "first_app_frame": first_app_frame,
        "first_app_frame_index": first_app_frame_index,
        "exit_info": _public_exit_info(exit_incident or exit_any),
        "sources": sources,
        "mutations": [],
        "claim_boundary": CRASH_CLAIM_BOUNDARY,
        "privacy": CRASH_PRIVACY_NOTICE,
    }


def _unavailable_gfx(reason: str) -> dict[str, Any]:
    keys = ("total_frames", "janky_frames", "janky_percent", "p50_ms", "p90_ms", "p95_ms", "p99_ms")
    return {
        "status": "unavailable",
        "reason": reason,
        "pid": None,
        **{k: None for k in keys},
        "missing_reasons": {k: reason for k in keys},
    }


def _unavailable_mem(reason: str) -> dict[str, Any]:
    keys = ("total_pss_kb", "java_heap_kb", "native_heap_kb", "graphics_kb")
    return {
        "status": "unavailable",
        "reason": reason,
        "pid": None,
        **{k: None for k in keys},
        "missing_reasons": {k: reason for k in keys},
    }


@operation("Collecting app performance snapshot")
def perf_snapshot(
    adb_path: Path,
    serial: str,
    package: str,
    *,
    runner: Any = subprocess.run,
    timeout: int = DEFAULT_ADB_TIMEOUT,
) -> dict[str, Any]:
    """Read-only `dumpsys gfxinfo` and `dumpsys meminfo` snapshot for `package`."""
    _validate_package(package)
    target = validate_target(serial)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise tagged(AppEvidenceError("`timeout` must be an integer from 1 to 120 seconds."), "logs.args_invalid")

    checked = [False]
    gfx_res = _guard_and_run(
        adb_path, target, ["shell", "dumpsys", "gfxinfo", package],
        runner=runner, timeout=timeout, preflight_checked=checked,
    )
    mem_res = _guard_and_run(
        adb_path, target, ["shell", "dumpsys", "meminfo", package],
        runner=runner, timeout=timeout, preflight_checked=checked,
    )

    if gfx_res["status"] != "observed" and mem_res["status"] != "observed":
        statuses = {gfx_res["status"], mem_res["status"]}
        if statuses == {"timeout"}:
            raise tagged(AppEvidenceError("Performance dumpsys queries timed out."), "adb.timeout")
        if "denied" in statuses:
            raise tagged(AppEvidenceError("Performance dumpsys queries were denied by the device."), "device.command_denied")
        raise tagged(AppEvidenceError("Performance dumpsys queries failed."), "device.command_failed")

    gfx = parse_gfxinfo(gfx_res["stdout"], package) if gfx_res["status"] == "observed" else _unavailable_gfx(f"query_{gfx_res['status']}")
    mem = parse_meminfo(mem_res["stdout"], package) if mem_res["status"] == "observed" else _unavailable_mem(f"query_{mem_res['status']}")

    if gfx["reason"] == "app_not_running" and mem["reason"] == "app_not_running":
        running: bool | None = False
    elif gfx["pid"] is not None or mem["pid"] is not None or gfx["status"] != "unavailable" or mem["status"] != "unavailable":
        running = True
    else:
        running = None

    return {
        "schema": PERF_SCHEMA,
        "device": target,
        "package": package,
        "running": running,
        "gfxinfo": gfx,
        "meminfo": mem,
        "sources": {
            "gfxinfo": gfx_res["status"],
            "meminfo": mem_res["status"],
        },
        "mutations": [],
        "claim_boundary": PERF_CLAIM_BOUNDARY,
    }


@operation("Resetting app frame counters")
def reset_frames(
    adb_path: Path,
    serial: str,
    package: str,
    *,
    runner: Any = subprocess.run,
    timeout: int = DEFAULT_ADB_TIMEOUT,
) -> dict[str, Any]:
    """Run `dumpsys gfxinfo PACKAGE reset` on an exact target device (acting: clears frame counters)."""
    _validate_package(package)
    target = validate_target(serial)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise tagged(AppEvidenceError("`timeout` must be an integer from 1 to 120 seconds."), "logs.args_invalid")

    checked = [False]
    res = _guard_and_run(
        adb_path, target, ["shell", "dumpsys", "gfxinfo", package, "reset"],
        runner=runner, timeout=timeout, preflight_checked=checked,
    )
    if res["status"] == "timeout":
        raise tagged(AppEvidenceError("Frame counter reset timed out."), "adb.timeout")
    if res["status"] == "denied":
        raise tagged(AppEvidenceError("Frame counter reset was denied by the device."), "device.command_denied")
    if res["status"] != "observed":
        raise tagged(AppEvidenceError("Frame counter reset failed."), "device.command_failed")

    if _NO_PROCESS_RE.search(res["stdout"]):
        return {
            "schema": RESET_FRAMES_SCHEMA,
            "ok": False,
            "device": target,
            "package": package,
            "running": False,
            "reset": False,
            "reason": "app_not_running",
            "acts_on_device": True,
            "mutations": [],
        }

    return {
        "schema": RESET_FRAMES_SCHEMA,
        "ok": True,
        "device": target,
        "package": package,
        "running": True,
        "reset": True,
        "reason": None,
        "gfxinfo_at_reset": parse_gfxinfo(res["stdout"], package),
        "acts_on_device": True,
        "mutations": ["gfxinfo_frames_reset"],
    }


def _resolve_activity_component(package: str, activity: str) -> str:
    if "/" in activity:
        pkg, _, cls = activity.partition("/")
        if pkg == package and safety.is_class_name(cls):
            return f"{pkg}/{cls}"
    elif safety.is_class_name(activity):
        return f"{package}/{activity}"
    raise tagged(
        AppEvidenceError("`activity` must be a valid Java/Kotlin activity class name for this package."),
        "app.launch_failed",
    )


@operation("Measuring cold app start")
def measure_cold_start(
    adb_path: Path,
    serial: str,
    package: str,
    *,
    activity: str | None = None,
    runner: Any = subprocess.run,
    timeout: int = LAUNCH_TIMEOUT,
) -> dict[str, Any]:
    """Acting operation: `am force-stop PACKAGE` followed by `am start -W` to measure a cold start.

    Stops the app's running processes and launches its activity on the target device.
    App data and the installed APK are not erased.
    """
    _validate_package(package)
    target = validate_target(serial)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise tagged(AppEvidenceError("`timeout` must be an integer from 1 to 120 seconds."), "logs.args_invalid")

    component = _resolve_activity_component(package, activity) if activity is not None else None
    checked = [False]

    if component is None:
        resolve_res = _guard_and_run(
            adb_path,
            target,
            [
                "shell", "cmd", "package", "resolve-activity", "--brief",
                "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.LAUNCHER",
                package,
            ],
            runner=runner,
            timeout=min(timeout, DEFAULT_ADB_TIMEOUT),
            preflight_checked=checked,
        )
        if resolve_res["status"] == "timeout":
            raise tagged(AppEvidenceError("Launcher activity lookup timed out."), "adb.timeout")
        if resolve_res["status"] == "denied":
            raise tagged(AppEvidenceError("Launcher activity lookup was denied."), "device.command_denied")
        if resolve_res["status"] != "observed":
            raise tagged(AppEvidenceError("Launcher activity lookup failed."), "device.command_failed")
        for line in reversed(resolve_res["stdout"].splitlines()):
            cand = line.strip()
            found = safety.COMPONENT_RE.fullmatch(cand)
            if found and found.group(1) == package:
                component = cand
                break
        if component is None:
            raise tagged(
                AppEvidenceError("No launcher activity was found for this package; pass `activity` explicitly."),
                "app.no_launcher_activity",
            )

    stop_res = _guard_and_run(
        adb_path, target, ["shell", "am", "force-stop", package],
        runner=runner, timeout=min(timeout, DEFAULT_ADB_TIMEOUT), preflight_checked=checked,
    )
    if stop_res["status"] == "timeout":
        raise tagged(AppEvidenceError("Force-stop before cold start timed out."), "adb.timeout")
    if stop_res["status"] == "denied":
        raise tagged(AppEvidenceError("Force-stop before cold start was denied."), "device.command_denied")
    if stop_res["status"] != "observed":
        raise tagged(AppEvidenceError("Force-stop before cold start failed."), "device.command_failed")

    start_res = _guard_and_run(
        adb_path, target, ["shell", "am", "start", "-W", "-n", component],
        runner=runner, timeout=timeout, preflight_checked=checked,
    )
    if start_res["status"] == "timeout":
        raise tagged(AppEvidenceError("Cold start launch timed out."), "adb.timeout")
    if start_res["status"] == "denied":
        raise tagged(AppEvidenceError("Cold start launch was denied."), "device.command_denied")

    combined_out = f"{start_res['stdout']}\n{start_res['stderr']}".strip()
    parsed = parse_start_time(combined_out)
    if start_res["status"] != "observed" or not parsed["ok"]:
        detail = parsed["error"] or clean_device_text(combined_out, 200) or "am start -W did not report Status: ok"
        raise tagged(
            AppEvidenceError(f"Cold start launch failed: {detail}"),
            "app.launch_failed",
        )

    return {
        "schema": COLD_START_SCHEMA,
        "ok": True,
        "device": target,
        "package": package,
        "component": parsed["activity"] or component,
        "launch_state": parsed["launch_state"],
        "this_time_ms": parsed["this_time_ms"],
        "total_time_ms": parsed["total_time_ms"],
        "wait_time_ms": parsed["wait_time_ms"],
        "missing_reasons": parsed["missing_reasons"],
        "acts_on_device": True,
        "mutations": ["force_stopped_package", "launched_activity"],
        "note": (
            "Stopped the app's processes and launched its activity on the device. "
            "Completion of am start -W does not prove UI readiness or absence of post-launch crashes."
        ),
    }


def _validate_new_output_path(output_path: Path) -> Path:
    if not isinstance(output_path, Path):
        output_path = Path(str(output_path))
    raw = str(output_path)
    if not raw or not raw.strip() or _CONTROL_RE.search(raw):
        raise tagged(AppEvidenceError("Supply a valid local output file path."), "host.os_error")
    if output_path.exists() or output_path.is_symlink():
        raise tagged(
            AppEvidenceError(f"Refusing to overwrite existing output path: {output_path}"),
            "host.os_error",
        )
    parent = output_path.parent
    if not parent.exists() or not parent.is_dir():
        raise tagged(
            AppEvidenceError(f"Output parent directory does not exist: {parent}"),
            "host.os_error",
        )
    return output_path


def _cleanup_remote_recording(
    adb_path: Path,
    serial: str,
    remote_path: str,
    *,
    runner: Any,
) -> bool:
    """Always attempt to delete `remote_path` on the phone; never mask an active exception."""
    rm_args = ["-s", serial, "shell", "rm", "-f", remote_path]
    try:
        validated = safety.validate_adb_args(rm_args)
    except safety.SafetyError:
        return False
    for _ in range(2):
        try:
            proc = runner(
                [str(adb_path), *validated],
                capture_output=True,
                check=False,
                timeout=CLEANUP_TIMEOUT,
                **_TEXT_DECODE,
            )
            return proc.returncode == 0
        except KeyboardInterrupt:
            # Second Ctrl-C during cleanup: try once more if possible, otherwise stop cleanly.
            continue
        except Exception:  # noqa: BLE001 - cleanup must never hide the primary error
            return False
    return False


def _commit_verified_recording(staging_path: Path, output_path: Path) -> tuple[int, str]:
    """Validate `ftyp` on `staging_path` and write exclusively to `output_path` (`O_EXCL`)."""
    try:
        with staging_path.open("rb") as src_check:
            header = src_check.read(32)
    except OSError as exc:
        raise tagged(AppEvidenceError("Pulled screen recording could not be read locally."), "host.os_error") from exc

    if not has_ftyp_header(header):
        raise tagged(
            AppEvidenceError("Pulled screen recording is empty or missing an MP4 ftyp header; discarded."),
            "device.command_failed",
        )

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(output_path, flags, 0o600)
    except FileExistsError as exc:
        raise tagged(
            AppEvidenceError(f"Refusing to overwrite existing output path: {output_path}"),
            "host.os_error",
        ) from exc
    except OSError as exc:
        raise tagged(
            AppEvidenceError(f"Could not create output file: {output_path}"),
            "host.os_error",
        ) from exc

    digest = hashlib.sha256()
    total_bytes = 0
    committed = False
    try:
        with os.fdopen(fd, "wb") as dst, staging_path.open("rb") as src:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
                digest.update(chunk)
                total_bytes += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        committed = True
    except OSError as exc:
        raise tagged(
            AppEvidenceError("Failed while writing the screen recording to disk."),
            "host.os_error",
        ) from exc
    finally:
        if not committed:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass

    return total_bytes, digest.hexdigest()


@operation("Recording device screen")
def record_screen(
    adb_path: Path,
    serial: str,
    output_path: Path,
    *,
    duration_s: int = DEFAULT_RECORD_SECONDS,
    bit_rate: int = DEFAULT_BIT_RATE,
    package: str | None = None,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Record the device screen for 1-60 s, pull to a new local MP4, verify `ftyp`, and delete the temp file."""
    target = validate_target(serial)
    if package is not None:
        _validate_package(package)
    if type(duration_s) is not int or not MIN_RECORD_SECONDS <= duration_s <= MAX_RECORD_SECONDS:
        raise AppEvidenceError(
            f"`duration_s` must be an integer from {MIN_RECORD_SECONDS} to {MAX_RECORD_SECONDS} seconds."
        )
    if type(bit_rate) is not int or not MIN_BIT_RATE <= bit_rate <= MAX_BIT_RATE:
        raise AppEvidenceError(
            f"`bit_rate` must be an integer from {MIN_BIT_RATE} to {MAX_BIT_RATE} bits per second."
        )
    destination = _validate_new_output_path(output_path)

    token = secrets.token_hex(8)
    remote_path = f"/data/local/tmp/adapt-rec-{token}.mp4"
    staging_path = destination.parent / f".{destination.name}.adapt-{token[:12]}.part"

    record_adb_args = [
        "-s", target, "shell", "screenrecord",
        "--time-limit", str(duration_s),
        "--bit-rate", str(bit_rate),
        remote_path,
    ]
    pull_adb_args = ["-s", target, "pull", remote_path, str(staging_path)]

    # Validate every argv against safety policy before anything starts on the phone.
    try:
        validated_record = safety.validate_adb_args(record_adb_args)
        validated_pull = safety.validate_adb_args(pull_adb_args)
        safety.validate_adb_args(["-s", target, "shell", "rm", "-f", remote_path])
    except safety.SafetyError as exc:
        if getattr(exc, "failure_id", None) is None:
            tagged(exc, "input.adb_args_refused")
        raise

    if runner is subprocess.run:
        preflight_adb_server(adb_path, validated_record)

    remote_started = False
    remote_cleaned = False
    record_timeout = duration_s + 20

    try:
        remote_started = True
        try:
            rec_proc = runner(
                [str(adb_path), *validated_record],
                capture_output=True,
                check=False,
                timeout=record_timeout,
                **_TEXT_DECODE,
            )
        except (safety.SafetyError, UnsafeAdbServerError):
            raise
        except subprocess.TimeoutExpired as exc:
            raise tagged(
                AppEvidenceError(f"screenrecord did not finish within {record_timeout} seconds."),
                "adb.timeout",
            ) from exc
        except OSError as exc:
            raise tagged(AppEvidenceError("Could not start adb for screenrecord."), "adb.exec_failed") from exc

        rec_out = rec_proc.stdout if isinstance(rec_proc.stdout, str) else ""
        rec_err = rec_proc.stderr if isinstance(rec_proc.stderr, str) else ""
        rec_combined = f"{rec_err}\n{rec_out}"
        if _DENIED_RE.search(rec_combined):
            raise tagged(
                AppEvidenceError("screenrecord was denied by the device."),
                "device.command_denied",
            )
        if rec_proc.returncode != 0:
            detail = clean_device_text(rec_err or rec_out, 200)
            msg = "screenrecord failed on the device." + (f" Device said: {detail}" if detail else "")
            raise tagged(AppEvidenceError(msg), "device.command_failed")

        try:
            pull_proc = runner(
                [str(adb_path), *validated_pull],
                capture_output=True,
                check=False,
                timeout=PULL_TIMEOUT,
                **_TEXT_DECODE,
            )
        except (safety.SafetyError, UnsafeAdbServerError):
            raise
        except subprocess.TimeoutExpired as exc:
            raise tagged(
                AppEvidenceError("adb pull of the screen recording timed out."),
                "adb.timeout",
            ) from exc
        except OSError as exc:
            raise tagged(AppEvidenceError("Could not start adb pull."), "adb.exec_failed") from exc

        pull_err = pull_proc.stderr if isinstance(pull_proc.stderr, str) else ""
        pull_out = pull_proc.stdout if isinstance(pull_proc.stdout, str) else ""
        if pull_proc.returncode != 0 or not staging_path.is_file():
            detail = clean_device_text(pull_err or pull_out, 200)
            msg = "adb pull did not retrieve the screen recording." + (f" adb said: {detail}" if detail else "")
            raise tagged(AppEvidenceError(msg), "device.command_failed")

        bytes_written, sha256 = _commit_verified_recording(staging_path, destination)
    finally:
        try:
            staging_path.unlink(missing_ok=True)
        except OSError:
            pass
        if remote_started:
            remote_cleaned = _cleanup_remote_recording(adb_path, target, remote_path, runner=runner)

    note = (
        "screenrecord stopped at its bounded time limit and the MP4 ftyp header was verified."
        if remote_cleaned
        else f"Recording saved, but deletion of {remote_path} on the device could not be confirmed."
    )
    return {
        "schema": RECORD_SCHEMA,
        "ok": True,
        "status": "recorded",
        "device": target,
        "package": package,
        "output_path": str(destination),
        "bytes": bytes_written,
        "sha256": sha256,
        "duration_s": duration_s,
        "bit_rate": bit_rate,
        "ftyp_verified": True,
        "remote_temp_path": remote_path,
        "remote_cleaned_up": remote_cleaned,
        "acts_on_device": True,
        "mutations": (
            ["recorded_temp_mp4_deleted"]
            if remote_cleaned
            else ["recorded_temp_mp4_cleanup_unconfirmed"]
        ),
        "note": note,
        "privacy": RECORD_PRIVACY_NOTICE,
    }


__all__ = [
    "COLD_START_SCHEMA",
    "CRASH_KINDS",
    "CRASH_SCHEMA",
    "MAX_RECORD_SECONDS",
    "MAX_STACK_FRAMES",
    "MIN_RECORD_SECONDS",
    "PERF_SCHEMA",
    "RECORD_SCHEMA",
    "RESET_FRAMES_SCHEMA",
    "AppEvidenceError",
    "clean_device_text",
    "crash_report",
    "has_ftyp_header",
    "measure_cold_start",
    "parse_crash_logcat",
    "parse_exit_info_records",
    "parse_gfxinfo",
    "parse_meminfo",
    "parse_start_time",
    "perf_snapshot",
    "record_screen",
    "reset_frames",
]
