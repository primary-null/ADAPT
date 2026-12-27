"""`adapt app network-trial`: does a flow still work on a slow connection, and was it really slow?

The limit is Android's own download limit, set and restored by `trial_run` through the
`network-degraded` profile. A stored setting does not prove that Android enforces it, so the speed is
measured on the phone before, during and after. The phone needs no download tool: your computer sends
one web request through the phone's `nc`, so the reply crosses the phone's network and then the USB cable.
Only http works: on Windows adb rewrites line ends in this stream, which would break encrypted data.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import typer

from adapt_adb import dev_options, rapid, safety, trial_run
from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.progress import operation
from adapt_adb.trial_run import Factor, TrialError

LIMIT = 16_000  # bytes per second, the value the network-degraded profile writes
FACTOR = Factor("slow-network", "network-degraded", "downloads limited to 16 kB/s")
FAST = 4 * LIMIT  # slower than this without the limit proves nothing about the limit
HELD = 1.5 * LIMIT
MIN_BYTES = 400_000  # a smaller file can end before the limit shows
MAX_BYTES = 2_000_000
WINDOW_S = 12.0
BURST_S = 3.0  # Android lets a first burst through at full speed
SILENT_S = 15.0
SETTLE_S = 1.0  # Android applies the limit just after it is written
MAX_HEAD = 64_000
ADDED_CR = os.name == "nt"  # adb.exe writes every line feed as two bytes
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*")
NOTE = ("The speed is measured beside your app, not inside it. One run at each speed does not show why a result differed. "
        "Uploads were not limited.")


class MeasureError(ValueError):
    """The file could not be downloaded through the phone."""

    failure_id = "app.trial_blocked"


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    path: str


@dataclass(frozen=True)
class Speed:
    """One download through the phone. `rate` is in bytes per second."""

    received: int
    seconds: float
    rate: float

    def report(self) -> dict[str, Any]:
        return {"received_bytes": self.received, "seconds": round(self.seconds, 2), "bytes_per_second": round(self.rate)}


def parse_url(url: str) -> Target:
    """A plain http address. Only its host and port ever reach the phone's shell."""
    problem = TrialError("--measure-url must be a plain http:// address of a file, without a user name or password. https is not supported here.")
    if len(url) > 2048 or not re.fullmatch(r"http://[\x21-\x7e]+", url):
        raise problem
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise problem from exc
    host = parts.hostname or ""
    if "@" in parts.netloc or not _HOST.fullmatch(host) or port == 0:
        raise problem
    return Target(host, port or 80, (parts.path or "/") + (f"?{parts.query}" if parts.query else ""))


def _chunks(adb: Path, serial: str, target: Target, request: bytes) -> Generator[tuple[float, bytes], None, None]:
    """Yield (time, data) until the server closes or stays silent for SILENT_S."""
    args = ["shell", "-T", "nc", "-w", "10", target.host, str(target.port)]
    if safety.match_agent_shell_shape(args) != "network_open":
        raise TrialError("The measurement address cannot be used.")
    process = subprocess.Popen(
        [str(adb), "-s", serial, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stdin, stdout = process.stdin, process.stdout
    assert stdin is not None and stdout is not None
    received: queue.Queue[tuple[float, bytes]] = queue.Queue()

    def read() -> None:
        # A thread, because a blocked pipe read cannot be interrupted by Ctrl+C or a time limit on Windows.
        data = b"-"
        while data:
            try:
                data = stdout.read1(65536)  # type: ignore[attr-defined]
            except (OSError, ValueError):
                data = b""
            received.put((time.monotonic(), data))

    threading.Thread(target=read, daemon=True).start()
    try:
        stdin.write(request)
        stdin.flush()  # stays open: closing it could end the connection before the reply
        silent = time.monotonic() + SILENT_S
        while time.monotonic() < silent:
            try:
                at, data = received.get(timeout=0.2)
            except queue.Empty:
                continue
            if not data:
                return
            silent = at + SILENT_S
            yield at, data
    except OSError as exc:
        raise MeasureError("The phone closed the connection.") from exc
    finally:
        process.kill()
        process.wait()


def measure(adb: Path, serial: str, target: Target, *, limited: bool) -> Speed:
    """Download through the phone for at most WINDOW_S or MAX_BYTES, and return the speed.

    Without the limit the time includes connecting, so the speed is never overstated. With it, the
    first burst is left out, because it is not what the limit does to a longer download.
    """
    request = (f"GET {target.path} HTTP/1.1\r\nHost: {target.host}{'' if target.port == 80 else f':{target.port}'}\r\n"
               "User-Agent: adapt\r\nAccept: */*\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n").encode("ascii")
    started = end = time.monotonic()
    first: float | None = None
    received = late = 0
    head = b""
    checked = False
    chunks = _chunks(adb, serial, target, request)
    try:
        for at, data in chunks:
            if not checked:
                head += data
                line = re.match(rb"HTTP/1\.[01] ([0-9]{3})[^\r\n]*\r+\n", head)
                if line is None:
                    if len(head) > MAX_HEAD or not (head.startswith(b"HTTP/1.") or b"HTTP/1.".startswith(head)):
                        raise MeasureError("The measurement address did not answer like a web server.")
                    continue
                if line[1] != b"200":
                    raise MeasureError(f"The measurement address answered {line[1].decode()} instead of a file (200). "
                                       "ADAPT does not follow redirects.")
                checked = True
            if first is None:
                first = at
            if at - first > WINDOW_S:
                break
            size = len(data) - (data.count(b"\n") if ADDED_CR else 0)
            received += size
            if at - first > BURST_S:
                late += size
            end = at
            if received >= MAX_BYTES:
                break
    finally:
        chunks.close()
    if first is None:
        raise MeasureError("No file arrived from the measurement address. Check that the phone can open it.")
    seconds = max(end - started, 0.001)
    if limited and end - first > 2 * BURST_S:
        return Speed(received, seconds, late / (end - first - BURST_S))
    return Speed(received, seconds, received / seconds)


def _judge(report: dict[str, Any], speeds: dict[str, Speed | None], problems: dict[str, str]) -> None:
    """Add what the measurements prove. Without a proven limit, a pass is not a pass on a slow network."""
    slow, after = speeds["limited"], speeds["after"]
    proven = slow is not None and 0 < slow.rate <= HELD
    report["limit_proven"] = proven
    report["measurements"] = {name: speed.report() if speed else None for name, speed in speeds.items()}
    if report["status"] == "cancelled":
        return
    gaps = report["gaps"]
    if report["trial"] is not None and not proven:
        gaps.append(problems.get("limited") or
                    f"The phone still downloaded at {_rate(slow)}, so Android did not enforce the limit.")
    if report["restore"]["status"] == "restored" and (after is None or after.rate < FAST):
        gaps.append(problems.get("after") or f"The setting is back, but the phone still downloaded at only {_rate(after)}.")
    if report["status"] == "passed" and gaps:
        report.update(status="inconclusive", exit_code=2, failure_id="app.trial_inconclusive",
                      reason="Both runs passed, but the slow connection is not fully confirmed.")
    elif report["status"] == "passed":
        report["reason"] = "The flow also passed on a connection that was measurably slow."
    elif report["status"] == "failed" and proven:
        report["reason"] = "The flow passed at normal speed and did not pass on the slow connection."


def _checked(serial: str, package: str, flow: Path, snapshot: Path, url: str) -> tuple[Target, str, list[dict[str, Any]], Path]:
    """Everything that can be checked without the phone."""
    target = parse_url(url)
    if dev_options._transport(dev_options._validate_serial(serial)) == "tcp":
        raise tagged(TrialError("This test slows the phone's network, so it needs a USB cable. Nothing was changed."),
                     "devopts.wireless_refused")
    _, name, steps, snapshot = rapid._checked(serial, package, flow, FACTOR.name, snapshot, {FACTOR.name: FACTOR})
    return target, name, steps, snapshot


def network_preview(serial: str, package: str, flow: Path, snapshot: Path, url: str) -> dict[str, Any]:
    """What `--yes` would do. Never contacts the phone or the address."""
    target, name, steps, snapshot = _checked(serial, package, flow, snapshot, url)
    return {"schema_version": 1, "status": "preview", "exit_code": 0, "serial": serial, "package": package, "flow": name,
            "trial_name": FACTOR.name, "trial_label": FACTOR.label, "snapshot": str(snapshot), "device_access": False,
            "measure_host": target.host, "steps": [step.get("label") or step["tool"] for step in steps],
            "note": "Nothing was run and the phone was not contacted. Add --yes to run it."}


@operation("Running the flow at normal and at slow speed")
def network_trial(serial: str, package: str, flow: Path, snapshot: Path, url: str) -> dict[str, Any]:
    """Measure and run at normal speed, limit downloads, measure and run again, restore, measure."""
    target, name, steps, snapshot = _checked(serial, package, flow, snapshot, url)
    speeds: dict[str, Speed | None] = {"before": None, "limited": None, "after": None}
    problems: dict[str, str] = {}

    def once(phone: trial_run.Phone) -> dict[str, Any]:
        if speeds["before"] is None:
            try:
                speed = speeds["before"] = measure(phone.adb, serial, target, limited=False)
            except MeasureError as exc:
                return {"status": "not_measured", "reason": str(exc)}
            if speed.rate < FAST:
                return {"status": "not_measured", "reason": f"The connection is already slow ({_rate(speed)}), so a limit would prove nothing."}
            if speed.received < MIN_BYTES:
                return {"status": "not_measured", "reason": f"The measurement file is too small. Use one of at least {MIN_BYTES // 1000} kB."}
        else:
            time.sleep(SETTLE_S)
            try:
                speeds["limited"] = measure(phone.adb, serial, target, limited=True)
            except MeasureError as exc:
                problems["limited"] = f"The slow speed could not be measured. {exc}"
        return rapid._run_once(phone.adb, serial, package, steps)

    def afterwards(phone: trial_run.Phone, report: dict[str, Any]) -> None:
        if report["restore"]["status"] != "restored" or report["status"] == "cancelled":
            return
        try:
            time.sleep(SETTLE_S)
            speeds["after"] = measure(phone.adb, serial, target, limited=False)
        except (MeasureError, KeyboardInterrupt) as exc:
            problems["after"] = f"The setting is back, but the speed afterwards could not be measured. {exc}".strip()

    report = rapid.run_factor(FACTOR, name, snapshot, serial, package, once, afterwards)
    _judge(report, speeds, problems)
    report.update(note=NOTE, measure_host=target.host)
    return report


def _rate(speed: Speed | None) -> str:
    return "an unknown speed" if speed is None else _kb(speed.rate)


def _kb(rate: float) -> str:
    return f"{rate / 1000:.1f} kB/s" if rate < 100_000 else f"{rate / 1000:,.0f} kB/s"


def _render(report: dict[str, Any]) -> str:
    if report["status"] == "preview":
        return "\n".join([
            "ADAPT / NETWORK TRIAL / PREVIEW", f"App: {report['package']}", f"Flow: {report['flow']}",
            f"1. Measure a download from {report['measure_host']} through the phone, then run the flow: " + ", ".join(report["steps"]),
            f"2. Save the original limit to {report['snapshot']}",
            "3. Limit the phone's downloads to 16 kB/s, measure again and run the flow again",
            "4. Put the original limit back and measure once more",
            "This slows every app on the phone during the second run. Measuring downloads up to about 5 MB.", report["note"]])
    lines = rapid._render_run(report).replace("ADAPT / RAPID RUN", "ADAPT / NETWORK TRIAL", 1).split("\n")
    shown = [f"{label} {_kb(item['bytes_per_second']) if item else 'not measured'}" for label, item in report["measurements"].items()]
    lines.insert(next(index for index, line in enumerate(lines) if line.startswith("Restore: ")), "Measured download: " + ", ".join(shown))
    return "\n".join(lines)


@dev.app_app.command("network-trial")
def network_trial_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact serial of a phone on a USB cable."),
    package: str = typer.Option(..., "--package", help="Your app's exact application ID. The flow must name the same one."),
    flow: Path = typer.Option(..., "--flow", help="The flow file to run twice, for example one that loads a page."),
    measure_url: str = typer.Option(..., "--measure-url", help="An http:// file of at least 400 kB that the phone can open."),
    snapshot: Path = typer.Option(..., "--snapshot", help="New file that keeps the original value for recovery."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Run it on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Run a flow at normal speed and on a slow connection, and measure that it really was slow."""
    try:
        report = (network_trial if yes else network_preview)(serial, package, flow, snapshot, measure_url)
        failure_id = report.pop("failure_id", None)
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        failure_id = classify(exc, area="dev_options")
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), 2000)}
    context = FailureContext.from_runtime(command="app network-trial")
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
