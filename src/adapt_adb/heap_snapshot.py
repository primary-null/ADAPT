"""`adapt app heap` captures and compares an Android app's Java/Kotlin heap.

Perfetto ART heap dumps: https://perfetto.dev/docs/data-sources/java-heap-profiler
Trace Processor tables: https://perfetto.dev/docs/analysis/sql-tables
"""

from __future__ import annotations

import csv
import io
import json
import re
import stat
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

import typer

from adapt_adb import development as dev
from adapt_adb.app_checks import _open
from adapt_adb.app_evidence import _validate_new_output_path, clean_device_text
from adapt_adb.dev_options import DeviceIdentity, DevOptionsError, _device_lock
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    query_failure_id,
    tagged,
)
from adapt_adb.mcp.leases import LeaseLockTimeout, LeaseManager
from adapt_adb.tool_catalog import TOOL_CATALOG, locate_tool
from adapt_adb.trace_flow import DETACHED_CONSOLE, Capture, Phone, _interrupts, _keep

MAX_TRACE = 256 * 1024 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_LISTED = 30
PAGE_SIZE = 8192  # Trace Processor reads the whole file again for every page.
MAX_CLASSES = 65536
CONFIG = """\
buffers {{ size_kb: 131072 fill_policy: DISCARD }}
data_sources {{ config {{ name: "android.java_hprof" java_hprof_config {{
  process_cmdline: "{package}" dump_smaps: false
}} }} }}
duration_ms: 20000
data_source_stop_timeout_ms: 20000
data_sources {{ config {{ name: "android.packages_list" }} }}
data_sources {{ config {{ name: "linux.process_stats"
  process_stats_config {{ scan_all_processes_on_start: true }}
}} }}
"""
NOTE = ("These are the sizes of the objects themselves. Objects they hold are counted separately if reachable. "
        "One snapshot cannot prove a leak. The app pauses briefly while the snapshot is taken. "
        "The file can contain class names and process names. This capture does not record the contents of strings or fields.")
EMPTY = ("Perfetto returned no reachable Java or Kotlin objects for this app. "
         "The app may have stopped, Android may have blocked shell profiling, or the heap dump may not have arrived in time.")

# A heap packet identifies its process by PID. Process metadata supplies the package name.
HEAP = """\
WITH target AS (
  SELECT h.upid, h.ts, h.truncated FROM heap_graph h JOIN process p ON h.upid = p.upid
  WHERE p.name = '{package}'{pid_filter}
  ORDER BY h.ts DESC, h.upid LIMIT 1
),
objects AS (
  SELECT o.type_id, o.self_size, o.native_size FROM heap_graph_object o
  JOIN target t ON t.upid = o.upid AND t.ts = o.graph_sample_ts WHERE o.reachable = 1
)
"""
TOTALS = """\
SELECT count(*) AS objects, sum(self_size) AS bytes, sum(native_size) AS native_bytes,
  coalesce((SELECT truncated FROM target), 0) AS truncated,
  EXISTS(SELECT 1 FROM stats WHERE value > 0 AND
    (severity IN ('data_loss', 'error') OR name = 'traced_buf_chunks_discarded')) AS losses
FROM objects;
"""
# The CSV shell leaves quotes within strings unescaped. Hex preserves class names and lets SQL bound their output size.
# Every loaded class has a type of its own, such as java.lang.Class<com.example.Main>. One row holds them all.
CLASSES = """\
, page AS (
  SELECT CASE WHEN c.name GLOB 'java.lang.Class<*' THEN 'java.lang.Class'
    ELSE IFNULL(c.deobfuscated_name, c.name) END AS name, count(*) AS objects,
    sum(o.self_size) AS bytes, sum(o.native_size) AS native_bytes
  FROM objects o JOIN heap_graph_class c ON o.type_id = c.id
  GROUP BY 1 ORDER BY {order} LIMIT {limit} OFFSET {offset}
)
SELECT CASE WHEN sum(2 * length(CAST(page.name AS BLOB))) OVER () <= 6000000 THEN hex(page.name) END AS name,
  objects, bytes, native_bytes FROM page ORDER BY {order};
"""
TOTAL_FIELDS = ("objects", "bytes", "native_bytes", "truncated", "losses")
CLASS_FIELDS = ("name", "objects", "bytes", "native_bytes")


def _problem(failure_id: str, message: str) -> ValueError:
    return tagged(dev.DevelopmentError(message), failure_id)


def _trace_problem(kind: str, message: str) -> ValueError:
    return _problem(f"app.trace_{kind}", message)


class HeapCapture(Capture):
    def start(self, package: str) -> None:
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=self.diagnostic, **DETACHED_CONSOLE)
        assert self.proc.stdin is not None
        with self.proc.stdin as stream:
            stream.write(CONFIG.format(package=package).encode("ascii"))


def _pid(session: dev.Session, package: str) -> int:
    found = session.query(["shell", "pidof", package])
    status, text = found["status"], found["text"]
    if status == "failed" or (status == "observed" and text == ""):
        raise _problem("app.memory_not_running", "The app is not running or Android could not find its process.")
    pids = (text or "").split()
    if status != "observed" or not pids or any(not re.fullmatch(r"[1-9][0-9]{0,9}", pid) for pid in pids):
        raise _problem(query_failure_id(status, "device.command_failed"), "The app's process ID could not be verified.")
    # A helper copy of the app can share its name, so ask Android which process is the app.
    records = _records(session, package)
    known = [pid for pid in pids if pid in records] if records else pids
    if len(known) != 1 or int(known[0]) > 2_147_483_647:
        raise _problem("device.command_failed", "The app's process ID could not be verified.")
    if records.get(known[0]):
        # Android freezes apps in the background. A frozen app answers the request only after it wakes up.
        raise _problem("app.memory_not_running", "Android has frozen the app in the background. "
                       "Open it on the phone, leave it on the screen and try again.")
    return int(known[0])


def _records(session: dev.Session, package: str) -> dict[str, bool]:
    """The processes Android runs under exactly this name, and whether each is frozen."""
    text = session.query(["shell", "dumpsys", "activity", "processes", package])["text"] or ""
    records: dict[str, bool] = {}
    current = None
    for line in text.splitlines():
        if line.lstrip().startswith(("*APP*", "*PERS*")):
            match = re.search(r"ProcessRecord\{\S+ ([0-9]+):" + re.escape(package) + r"/", line)
            current = match[1] if match else None
            if current:
                records[current] = False
        elif current and re.search(r"\bisFrozen=true\b", line):
            records[current] = True
    return records


def _retrieve(phone: Phone, identity: DeviceIdentity, path: str, staging: Path, capture: HeapCapture,
              cleanup: dict[str, Any], interrupted: threading.Event) -> None:
    try:
        code = capture.finish()
    except (OSError, subprocess.TimeoutExpired):
        code = None
    if phone.hardware() != (identity.ro_serialno, identity.build_fingerprint):
        raise _trace_problem("cleanup", "The selected phone could not be verified for heap snapshot cleanup.")
    if code != 0 and phone.sessions() != 0:
        raise _trace_problem("cleanup", "The end of the heap capture could not be confirmed for cleanup.")
    cleanup["stopped"] = True
    if phone.absent(path):
        cleanup["remote_removed"] = True
        if code == 0:
            return
    if not cleanup["remote_removed"] and phone.shell("test", "!", "-L", path).returncode:
        raise _trace_problem("cleanup", "The temporary heap snapshot path on the phone could not be verified.")
    try:
        if code != 0:
            if capture.problem() == "storage":
                raise _trace_problem("storage", "The phone ran out of space for the heap snapshot.")
            raise _trace_problem("capture", "Perfetto did not confirm a successful heap capture.")
        if interrupted.is_set():
            return
        size = phone.read("stat", "-c", "%s", path)
        if not re.fullmatch(r"[0-9]{1,10}", size) or int(size) > MAX_TRACE:
            raise _trace_problem("copy", "The heap snapshot file size could not be read or exceeded 256 MiB.")
        copied = phone.run(["pull", path, str(staging)], timeout=30)
        if copied.returncode or not staging.is_file() or staging.stat().st_size != int(size):
            raise _trace_problem("copy", "The heap snapshot could not be copied and verified on your computer.")
        cleanup["copied"] = True
    finally:
        if not cleanup["remote_removed"]:
            phone.shell("rm", "-f", path)
            cleanup["remote_removed"] = phone.absent(path)


def _capture(phone: Phone, identity: DeviceIdentity, package: str, staging: Path, report: dict[str, Any]) -> None:
    path = f"/data/misc/perfetto-traces/adapt-flow-{uuid.uuid4().hex}.pftrace"
    if not phone.absent(path):
        raise _trace_problem("capture", "A new temporary heap snapshot path could not be verified on the phone.")
    interrupted = threading.Event()
    cleanup = report["cleanup"]
    try:
        with _interrupts(interrupted, interrupted), tempfile.TemporaryFile(dir=staging.parent) as diagnostic:
            # Allow both the 20-second trace duration and the configured 20-second data-source stop.
            capture = HeapCapture(phone, path, 40, diagnostic)
            if phone.sessions():
                raise _trace_problem("busy", "Another tracing session is active on the phone.")
            if interrupted.is_set():
                raise KeyboardInterrupt
            try:
                capture.start(package)
                if capture.started(phone, interrupted):
                    if phone.sessions() > 1:
                        raise _trace_problem("busy", "Another tracing session appeared while the heap capture started.")
                elif not interrupted.is_set() and capture.proc.poll() is None:
                    raise _trace_problem("capture", "Perfetto did not confirm that the heap capture started.")
            except KeyboardInterrupt:
                interrupted.set()
            finally:
                if capture.proc is not None:
                    cleanup.update(stopped=False, copied=False, remote_removed=False, remote_path=path)
                    try:
                        _retrieve(phone, identity, path, staging, capture, cleanup, interrupted)
                    finally:
                        if cleanup["remote_removed"]:
                            cleanup.pop("remote_path")
                            report["effects"] = (
                                "The temporary heap snapshot file was written and removed on the phone." if cleanup["copied"]
                                else "ADAPT verified that the temporary heap snapshot path was clear on the phone."
                            )
                        else:
                            report["effects"] = "ADAPT could not verify removal of the temporary heap snapshot path on the phone."
                            report["cleanup_failure_id"] = "app.trace_cleanup"
                            if not interrupted.is_set():
                                raise _trace_problem("cleanup", report["effects"]) from None
    finally:
        if interrupted.is_set():
            raise KeyboardInterrupt


def _number(value: str) -> int | None:
    if value == "[NULL]":
        return None
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > 2**63 - 1:
        raise ValueError
    return int(value)


def _class_name(value: str) -> str:
    if not re.fullmatch(r"(?:[0-9A-F]{2})+", value):
        raise ValueError
    return bytes.fromhex(value).decode("utf-8")


def _query(processor: str, trace: Path, sql: str, fields: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    try:
        with tempfile.TemporaryFile(dir=trace.parent) as output:
            result = subprocess.run([processor, "-Q", sql, str(trace)], check=False, stdout=output,
                                    stderr=subprocess.DEVNULL, timeout=30, **DETACHED_CONSOLE)
            output.seek(0)
            raw = output.read(MAX_OUTPUT + 1)
        if result.returncode or len(raw) > MAX_OUTPUT:
            raise ValueError
        rows = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
        if next(rows, None) != list(fields):
            raise ValueError
        parsed = []
        for row in rows:
            if len(row) != len(fields) or len(parsed) >= limit:
                raise ValueError
            parsed.append({key: _class_name(value) if key == "name" else _number(value) for key, value in zip(fields, row)})
        return parsed
    except subprocess.TimeoutExpired:
        raise _trace_problem("query_timeout", "Trace Processor ran out of time reading the heap snapshot.") from None
    except (OSError, ValueError, csv.Error):
        raise _trace_problem("query", "Trace Processor could not read the expected heap snapshot data.") from None


def _totals(processor: str, trace: Path, heap: str) -> dict[str, int | None]:
    rows = _query(processor, trace, heap + TOTALS, TOTAL_FIELDS, 1)
    if (len(rows) != 1 or rows[0]["truncated"] not in {0, 1} or rows[0]["losses"] not in {0, 1}
            or rows[0]["objects"] is None or (rows[0]["objects"] and rows[0]["bytes"] is None)):
        raise _trace_problem("query", "Trace Processor did not return the expected heap totals.")
    totals = rows[0]
    if totals["truncated"] or totals["losses"]:
        raise _trace_problem("loss", "Perfetto reported lost or unreadable heap snapshot data.")
    return totals


def _classes(processor: str, trace: Path, heap: str, *, compare: bool = False) -> list[dict[str, Any]]:
    order = "name" if compare else "bytes DESC, name"
    limit = PAGE_SIZE if compare else MAX_LISTED
    rows: list[dict[str, Any]] = []
    for offset in range(0, MAX_CLASSES + 1, limit):
        page = _query(processor, trace, heap + CLASSES.format(order=order, limit=limit, offset=offset), CLASS_FIELDS, limit)
        if any(not row["objects"] or row["bytes"] is None for row in page):
            raise _trace_problem("query", "Trace Processor did not return the expected heap class sizes.")
        rows.extend(page)
        if len(rows) > MAX_CLASSES:
            raise _trace_problem("query", "The heap snapshot contains too many classes to compare.")
        if not compare or len(page) < limit:
            return rows
    raise _trace_problem("query", "The heap snapshot contains too many classes to compare.")


def _compare(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> list[dict[str, Any]]:
    old, new = ({row["name"]: (row["objects"], row["bytes"]) for row in rows} for rows in (before, after))
    changes = []
    for name in old.keys() | new.keys():
        old_objects, old_bytes = old.get(name, (0, 0))
        new_objects, new_bytes = new.get(name, (0, 0))
        if (new_objects, new_bytes) != (old_objects, old_bytes):
            changes.append({"name": name, "objects_delta": new_objects - old_objects, "bytes_delta": new_bytes - old_bytes})
    changes.sort(key=lambda row: (-row["bytes_delta"], -row["objects_delta"], row["name"]))
    return changes[:MAX_LISTED]


def _stage_comparison(source: Path, staging: Path) -> None:
    info = source.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_TRACE:
        raise _problem("app.validation_failed", "Choose a nonempty comparison trace file no larger than 256 MiB.")
    with source.open("rb") as original, staging.open("wb") as copy:
        # Bound the copy even if the original grows after the size check.
        for _ in range(MAX_TRACE // (1024 * 1024)):
            block = original.read(1024 * 1024)
            if not block:
                break
            copy.write(block)
        if original.read(1) or copy.tell() != info.st_size:
            raise _problem("app.validation_failed", "The comparison trace changed while it was being read.")


def _measure(processor: str, staging: Path, package: str, pid: int, api: int, baseline: list[dict[str, Any]] | None,
             report: dict[str, Any]) -> None:
    heap = HEAP.format(package=package, pid_filter=f" AND p.pid = {pid}")
    totals = _totals(processor, staging, heap) if staging.is_file() and staging.stat().st_size > 0 else None
    if not totals or not totals["objects"]:
        report.update(status="empty", summary=EMPTY, failure_id="app.trace_empty")
        return
    rows = _classes(processor, staging, heap, compare=baseline is not None)
    if not rows:
        raise _trace_problem("query", "The heap snapshot had objects but no readable class names.")
    if baseline is not None:
        report["comparison"] = _compare(baseline, rows)
        rows.sort(key=lambda row: (-row["bytes"], row["name"]))
    report.update(status="captured", exit_code=0, total_objects=totals["objects"], total_bytes=totals["bytes"],
                  total_native_bytes=totals["native_bytes"] if api >= 33 else None, classes=rows[:MAX_LISTED],
                  summary=f"The app paused briefly for the snapshot. {totals['objects']:,} reachable objects "
                          f"use {totals['bytes']:,} bytes.")
    for row in report["classes"] + report.get("comparison", []):
        row["name"] = clean_device_text(row["name"])
    if api < 33:
        for row in report["classes"]:
            row["native_bytes"] = None


def app_heap(serial: str, package: str, *, save: Path | None = None, compare: Path | None = None) -> dict[str, Any]:
    """Capture reachable Java/Kotlin objects by class and optionally compare them with a saved trace."""
    report: dict[str, Any] = {
        "schema_version": 1, "status": "failed", "exit_code": 2, "total_objects": None, "total_bytes": None,
        "total_native_bytes": None,
        "classes": [], "cleanup": {}, "mutations": [], "note": NOTE,
    }
    temp = None
    try:
        package = dev.validate_package(package)
        report["package"] = package
        if save is not None:
            save = _validate_new_output_path(save)
        locations = locate_tool(TOOL_CATALOG["perfetto"])["locations"]
        processor = next((item["path"] for item in locations if item["candidate"] == "trace_processor_shell"), None)
        if processor is None:
            raise _trace_problem("tool_missing", "Install Perfetto Trace Processor and add trace_processor_shell to your PATH.")
        baseline = None
        with tempfile.TemporaryDirectory(prefix="adapt-heap-") as temp:
            staging = Path(temp) / "capture.pftrace"
            if compare is not None:
                earlier = Path(temp) / "comparison.pftrace"
                _stage_comparison(compare, earlier)
                heap = HEAP.format(package=package, pid_filter="")
                if not _totals(processor, earlier, heap)["objects"]:
                    raise _problem("app.validation_failed", "The comparison trace has no usable heap snapshot for this package.")
                baseline = _classes(processor, earlier, heap, compare=True)
            session, app, api = _open(serial, package)
            if api < 30:
                raise _problem("app.validation_failed", "Heap snapshots need Android 11 or newer.")
            dump = session.query(["shell", "dumpsys", "package", package])
            flags = dev.parse_package_dump(dump["text"], package) if dump["status"] == "observed" else {}
            if flags.get("debuggable") is False and flags.get("profileable_by_shell") is False:
                raise _problem("app.validation_failed", "This app is neither debuggable nor profileable from the shell.")
            phone = Phone(serial, session.adb)
            identity = phone.identity()
            if identity.android_user != app["android_user"]:
                raise _trace_problem("identity", "The current Android user changed during heap snapshot preflight.")
            manager = LeaseManager()
            manager.set_client("adapt app heap")
            try:
                if manager.acquire(identity.ro_serialno, call_s=120) is not None:
                    raise _problem("device.busy", "Another ADAPT session is using the selected phone.")
                with _device_lock(identity):
                    if phone.identity() != identity:
                        raise _trace_problem("identity", "The phone or its current Android user changed during preflight.")
                    pid = _pid(session, package)
                    _capture(phone, identity, package, staging, report)
            finally:
                manager.release_all()
            if save is not None and report["cleanup"].get("copied"):
                _keep(staging, save)
                report["cleanup"]["saved"] = clean_device_text(str(save))
            _measure(processor, staging, package, pid, api, baseline, report)
    except KeyboardInterrupt:
        report.update(status="cancelled", exit_code=130, summary="The heap snapshot was cancelled.", failure_id="app.trace_cancelled")
    except (ValueError, OSError, UnsafeAdbServerError, DevOptionsError, LeaseLockTimeout) as exc:
        failure_id = classify(exc)
        message = clean_device_text(str(exc)) if isinstance(exc, ValueError) else "The heap snapshot could not be completed."
        if isinstance(exc, OSError) and compare is not None and not report["cleanup"]:
            message = "The comparison trace could not be read on your computer."
        report.update(status="failed", exit_code=2, summary=message, failure_id=failure_id)
    finally:
        if temp is not None:
            report["cleanup"]["local_removed"] = not Path(temp).exists()
    return report


def _render(report: dict[str, Any]) -> str:
    lines = [report["summary"]]
    for row in report["classes"]:
        native = f", {row['native_bytes']:,} native bytes" if row["native_bytes"] else ""
        label = " (the app's loaded classes)" if row["name"] == "java.lang.Class" else ""
        lines.append(f"  {row['name']}{label}: {row['objects']:,} objects, {row['bytes']:,} bytes{native}.")
    if "comparison" in report:
        lines.append("Changes since the saved snapshot." if report["comparison"] else "Class counts and sizes matched.")
        for row in report["comparison"]:
            lines.append(f"  {row['name']}: {row['objects_delta']:+,} objects, {row['bytes_delta']:+,} bytes.")
    if "effects" in report and report["effects"] != report["summary"]:
        lines.append(report["effects"])
    if path := report["cleanup"].get("remote_path"):
        lines.append(f"Temporary path: {path}")
    if saved := report["cleanup"].get("saved"):
        lines.append(f"Snapshot saved at {saved}.")
    if report["cleanup"].get("stopped"):
        lines.append(report["note"])
    return "\n".join(lines)


@dev.app_app.command("heap")
def heap_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Exact Android application ID."),
    save: Path | None = typer.Option(None, "--save", help="Keep the heap snapshot at a new local path."),  # noqa: B008
    compare: Path | None = typer.Option(None, "--compare", help="Compare with a saved heap snapshot."),  # noqa: B008
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Show which Java and Kotlin classes use a running app's memory."""
    report = app_heap(serial, package, save=save, compare=compare)
    failure_id = report.pop("failure_id", None)
    context = FailureContext.from_runtime(command="app heap")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        typer.echo(_render(report))
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
