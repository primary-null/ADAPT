"""CLI commands for app crash evidence (`adapt app crash`), performance (`adapt app perf`)
and bounded screen recording (`adapt record`).

All three run ADB exclusively through ADAPT's argv safety check and the port-5037 preflight,
and emit a single JSON object with a `schema` field on stdout when `--json` is requested.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, NoReturn

import typer

from adapt_adb import device_groups, failure_report
from adapt_adb.adb import AdbProbeError, resolve_adb
from adapt_adb.app_evidence import (
    CRASH_SCHEMA,
    DEFAULT_BIT_RATE,
    DEFAULT_CRASH_LOG_LINES,
    DEFAULT_RECORD_SECONDS,
    MAX_BIT_RATE,
    MAX_CRASH_LOG_LINES,
    MAX_RECORD_SECONDS,
    MIN_BIT_RATE,
    MIN_RECORD_SECONDS,
    PERF_SCHEMA,
    RECORD_SCHEMA,
    AppEvidenceError,
    crash_report,
    measure_cold_start,
    perf_snapshot,
    record_screen,
    reset_frames,
)
from adapt_adb.cli_input import grouped_devices
from adapt_adb.device_state import DetectionError, validate_target
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    device_state_failure_id,
    device_state_key,
    emit_failure,
    tagged,
)
from adapt_adb.safety import SafetyError, validate_adb_args

_TEXT_DECODE: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"}


def _cli_runner(adb_path: Path) -> Any:
    """`subprocess.run`-compatible runner that validates every ADB argv before spawning."""

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        tokens = [str(item) for item in argv]
        if not tokens or tokens[0] != str(adb_path):
            raise tagged(SafetyError("Runner only executes the resolved adb binary."), "input.adb_args_refused")
        validate_adb_args(tokens[1:])
        return subprocess.run(tokens, check=bool(kwargs.pop("check", False)), **kwargs)

    return _run


def _fail(
    *,
    schema: str,
    json_output: bool,
    message: str,
    failure_id: str | None,
    code: int = 2,
    ctx_kwargs: dict[str, Any] | None = None,
) -> NoReturn:
    context = FailureContext.from_runtime(command=current_command(), **(ctx_kwargs or {}))
    if json_output:
        payload: dict[str, Any] = {
            "schema": schema,
            "ok": False,
            "status": "refused" if code in (2, 3) else "failed",
            "error": message,
        }
        if failure_id:
            payload = attach_failure(payload, failure_id, context)
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
        if failure_id:
            emit_failure(failure_id, context)
    raise typer.Exit(code=code)


def _resolve_cli_device(
    *,
    device: str | None,
    acts_on_device: bool,
    schema: str,
    json_output: bool,
) -> tuple[Path, str]:
    """Resolve `adb` and the target transport, requiring an exact target whenever acting."""
    if acts_on_device and (device is None or not str(device).strip()):
        _fail(
            schema=schema,
            json_output=json_output,
            message="This command acts on the device and requires an explicit -s/--device target.",
            failure_id="device.explicit_required",
            code=2,
        )

    requested: str | None = None
    if device is not None:
        try:
            requested = validate_target(device)
        except DetectionError as exc:
            _fail(
                schema=schema,
                json_output=json_output,
                message=str(exc),
                failure_id=classify(exc),
                code=2,
            )

    adb_path = resolve_adb()
    if adb_path is None:
        _fail(
            schema=schema,
            json_output=json_output,
            message="adb binary not found. Run 'adapt setup'.",
            failure_id="adb.not_found",
            code=2,
            ctx_kwargs={"adb_resolved": False},
        )

    try:
        preflight_adb_server(adb_path, ["devices"])
    except UnsafeAdbServerError as exc:
        _fail(
            schema=schema,
            json_output=json_output,
            message=str(exc),
            failure_id=failure_report.classify(exc),
            code=3,
        )

    try:
        devices = grouped_devices(adb_path, requested=None if acts_on_device else requested)
    except AdbProbeError as exc:
        _fail(
            schema=schema,
            json_output=json_output,
            message="ADB device enumeration failed; target state is unknown.",
            failure_id=failure_report.classify(exc),
            code=1,
        )

    if requested is not None:
        target = requested if acts_on_device else (device_groups.resolve_device_name(requested, devices) or requested)
        matched = next((d for d in devices if d["device"] == target), None)
        if matched is None:
            _fail(
                schema=schema,
                json_output=json_output,
                message=f"Device '{requested}' is not among connected transports. Run `adapt devices`.",
                failure_id="device.not_found",
                code=2,
            )
        if matched.get("state") != "device":
            state_key = device_state_key(matched.get("state"))
            _fail(
                schema=schema,
                json_output=json_output,
                message=f"Device '{target}' is in state '{matched.get('state')}', not 'device'.",
                failure_id=device_state_failure_id(state_key),
                code=2,
                ctx_kwargs={"device_state": state_key},
            )
        return adb_path, target

    ready = [d for d in devices if d.get("state") == "device"]
    if len(ready) == 1:
        return adb_path, ready[0]["device"]
    if len(ready) > 1:
        _fail(
            schema=schema,
            json_output=json_output,
            message=f"Multiple ready devices connected ({len(ready)}); specify one with -s/--device.",
            failure_id="device.multiple",
            code=2,
            ctx_kwargs={"ready_count": len(ready)},
        )
    if len(devices) == 1:
        state_key = device_state_key(devices[0].get("state"))
        _fail(
            schema=schema,
            json_output=json_output,
            message=f"Device '{devices[0]['device']}' is in state '{devices[0].get('state')}', not 'device'.",
            failure_id=device_state_failure_id(state_key),
            code=2,
            ctx_kwargs={"device_state": state_key},
        )
    _fail(
        schema=schema,
        json_output=json_output,
        message="No ready Android device is connected. Run `adapt devices`.",
        failure_id="device.none_ready",
        code=2,
    )


def _handle_evidence_error(exc: BaseException, *, schema: str, json_output: bool) -> NoReturn:
    if isinstance(exc, UnsafeAdbServerError):
        _fail(schema=schema, json_output=json_output, message=str(exc), failure_id=classify(exc), code=3)
    if isinstance(exc, SafetyError) and not isinstance(exc, AppEvidenceError):
        _fail(
            schema=schema,
            json_output=json_output,
            message="ADAPT's safety rules refused the ADB command before it ran.",
            failure_id="input.adb_args_refused",
            code=2,
        )
    fid = classify(exc)
    code = 1 if fid in {"adb.timeout", "adb.exec_failed", "device.command_failed", "device.command_denied", "app.launch_failed"} else 2
    _fail(schema=schema, json_output=json_output, message=str(exc), failure_id=fid, code=code)


def _render_crash_human(report: dict[str, Any]) -> str:
    lines = [
        "ADAPT / APP CRASH",
        f"Device: {report['device']}   Package: {report['package']}",
        f"Kind: {report['kind']}",
    ]
    if report["since"]:
        lines.append(f"Since: {report['since']}")
    if report["time"] or report["process"]:
        proc = report["process"] or "unknown"
        pid_part = f" (pid {report['pid']})" if report["pid"] is not None else ""
        lines.append(f"When / Process: {report['time'] or 'unknown'}   {proc}{pid_part}")
    if report["exception_class"] or report["message"]:
        head = report["exception_class"] or ""
        msg = report["message"] or ""
        sep = ": " if head and msg else ""
        lines.append(f"Detail: {head}{sep}{msg}")
    if report["first_app_frame"]:
        lines.append(f"First app frame: {report['first_app_frame']}")
    if report["frames"]:
        lines.append(f"Stack frames ({len(report['frames'])}{' shown, truncated' if report['frames_truncated'] else ''}):")
        for frame in report["frames"]:
            marker = "  [first app frame]" if frame["is_first_app_frame"] else ("  [app]" if frame["is_app_frame"] else "")
            lines.append(f"  #{frame['index']:02d} {frame['text']}{marker}")
    lines.append(f"Note: {report['claim_boundary']}")
    if report["message"]:
        lines.append(f"Privacy: {report['privacy']}")
    return "\n".join(lines)


def _fmt_metric(val: Any, unit: str = "", reason: str | None = None) -> str:
    if val is None:
        return f"null ({reason or 'unavailable'})"
    return f"{val}{unit}"


def _render_perf_human(report: dict[str, Any]) -> str:
    lines = [
        "ADAPT / APP PERF",
        f"Device: {report['device']}   Package: {report['package']}   Mode: {report['mode']}",
    ]
    if "cold_start" in report and report["cold_start"] is not None:
        cs = report["cold_start"]
        cm = cs.get("missing_reasons") or {}
        lines.append(
            "Cold start: "
            f"state={_fmt_metric(cs['launch_state'], reason=cm.get('launch_state'))}, "
            f"total={_fmt_metric(cs['total_time_ms'], ' ms', cm.get('total_time_ms'))}, "
            f"wait={_fmt_metric(cs['wait_time_ms'], ' ms', cm.get('wait_time_ms'))}"
        )
    if "frame_reset" in report and report["frame_reset"] is not None:
        fr = report["frame_reset"]
        lines.append("Frame reset: " + ("reset" if fr["reset"] else f"not reset ({fr['reason']})"))
    if "gfxinfo" in report and report["gfxinfo"] is not None:
        gfx = report["gfxinfo"]
        gm = gfx.get("missing_reasons") or {}
        lines.append(
            "Frames (gfxinfo): "
            f"total={_fmt_metric(gfx['total_frames'], reason=gm.get('total_frames'))}, "
            f"janky={_fmt_metric(gfx['janky_frames'], reason=gm.get('janky_frames'))} "
            f"({_fmt_metric(gfx['janky_percent'], '%', gm.get('janky_percent'))}), "
            f"p50={_fmt_metric(gfx['p50_ms'], ' ms', gm.get('p50_ms'))}, "
            f"p90={_fmt_metric(gfx['p90_ms'], ' ms', gm.get('p90_ms'))}, "
            f"p95={_fmt_metric(gfx['p95_ms'], ' ms', gm.get('p95_ms'))}, "
            f"p99={_fmt_metric(gfx['p99_ms'], ' ms', gm.get('p99_ms'))}"
        )
    if "meminfo" in report and report["meminfo"] is not None:
        mem = report["meminfo"]
        mm = mem.get("missing_reasons") or {}
        lines.append(
            "Memory (meminfo): "
            f"total_pss={_fmt_metric(mem['total_pss_kb'], ' KB', mm.get('total_pss_kb'))}, "
            f"java_heap={_fmt_metric(mem['java_heap_kb'], ' KB', mm.get('java_heap_kb'))}, "
            f"native_heap={_fmt_metric(mem['native_heap_kb'], ' KB', mm.get('native_heap_kb'))}, "
            f"graphics={_fmt_metric(mem['graphics_kb'], ' KB', mm.get('graphics_kb'))}"
        )
    lines.append(f"Note: {report['claim_boundary']}")
    return "\n".join(lines)


def crash_command(
    package: str = typer.Option(..., "--package", help="Exact Android application ID, for example com.example.app."),
    device: str | None = typer.Option(
        None, "--device", "--serial", "-s",
        help="ADB transport name from `adapt devices` (required when more than one device is connected).",
    ),
    since: str | None = typer.Option(
        None, "--since",
        help="Only report crashes or ANRs at or after this device log mark (MM-DD HH:MM:SS.mmm).",
    ),
    lines: int = typer.Option(
        DEFAULT_CRASH_LOG_LINES, "--lines",
        help=f"Maximum crash-buffer lines to inspect (1-{MAX_CRASH_LOG_LINES}).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON object with `schema` on stdout."),
) -> None:
    """Check whether an installed app crashed or stopped responding, combining exit-info and crash logcat."""
    adb_path, target = _resolve_cli_device(
        device=device, acts_on_device=False, schema=CRASH_SCHEMA, json_output=json_output
    )
    try:
        report = crash_report(
            adb_path, target, package, since=since, max_lines=lines, runner=_cli_runner(adb_path)
        )
    except (AppEvidenceError, DetectionError, SafetyError, UnsafeAdbServerError) as exc:
        _handle_evidence_error(exc, schema=CRASH_SCHEMA, json_output=json_output)

    if json_output:
        typer.echo(json.dumps(report, indent=2))
    else:
        typer.echo(_render_crash_human(report))


def perf_command(
    package: str = typer.Option(..., "--package", help="Exact Android application ID, for example com.example.app."),
    device: str | None = typer.Option(
        None, "--device", "--serial", "-s",
        help="ADB transport name from `adapt devices` (always required with --reset-frames or --cold-start).",
    ),
    reset: bool = typer.Option(
        False, "--reset-frames",
        help="Reset accumulated `dumpsys gfxinfo` frame stats for this app (acts on the device).",
    ),
    cold_start: bool = typer.Option(
        False, "--cold-start",
        help="Force-stop and launch the app with `am start -W` to measure cold start time (acts on the device).",
    ),
    activity: str | None = typer.Option(
        None, "--activity",
        help="With --cold-start: activity class such as .MainActivity (default: launcher activity).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON object with `schema` on stdout."),
) -> None:
    """Capture a `gfxinfo` and `meminfo` snapshot, reset frame counters, or measure a cold start."""
    if activity is not None and not cold_start:
        _fail(
            schema=PERF_SCHEMA,
            json_output=json_output,
            message="--activity is only used with --cold-start.",
            failure_id="app.evidence_args_invalid",
            code=2,
        )

    acts = bool(reset or cold_start)
    adb_path, target = _resolve_cli_device(
        device=device, acts_on_device=acts, schema=PERF_SCHEMA, json_output=json_output
    )
    runner = _cli_runner(adb_path)

    try:
        if reset and not cold_start:
            reset_rep = reset_frames(adb_path, target, package, runner=runner)
            report: dict[str, Any] = {
                "schema": PERF_SCHEMA,
                "mode": "reset_frames",
                "device": target,
                "package": package,
                "running": reset_rep["running"],
                "frame_reset": {k: v for k, v in reset_rep.items() if k != "schema"},
                "cold_start": None,
                "gfxinfo": reset_rep.get("gfxinfo_at_reset"),
                "meminfo": None,
                "acts_on_device": True,
                "mutations": reset_rep["mutations"],
                "claim_boundary": "Frame counters were reset on the device (`dumpsys gfxinfo PACKAGE reset`).",
            }
        elif cold_start:
            cold_rep = measure_cold_start(adb_path, target, package, activity=activity, runner=runner)
            mutations = list(cold_rep["mutations"])
            reset_info: dict[str, Any] | None = None
            if reset:
                reset_rep = reset_frames(adb_path, target, package, runner=runner)
                reset_info = {k: v for k, v in reset_rep.items() if k != "schema"}
                mutations.extend(reset_rep["mutations"])
            snap = perf_snapshot(adb_path, target, package, runner=runner)
            report = {
                "schema": PERF_SCHEMA,
                "mode": "cold_start",
                "device": target,
                "package": package,
                "running": snap["running"],
                "cold_start": {k: v for k, v in cold_rep.items() if k != "schema"},
                "frame_reset": reset_info,
                "gfxinfo": snap["gfxinfo"],
                "meminfo": snap["meminfo"],
                "sources": snap["sources"],
                "acts_on_device": True,
                "mutations": mutations,
                "claim_boundary": snap["claim_boundary"],
            }
        else:
            snap = perf_snapshot(adb_path, target, package, runner=runner)
            report = {
                **snap,
                "schema": PERF_SCHEMA,
                "mode": "snapshot",
                "cold_start": None,
                "frame_reset": None,
                "acts_on_device": False,
            }
    except (AppEvidenceError, DetectionError, SafetyError, UnsafeAdbServerError) as exc:
        _handle_evidence_error(exc, schema=PERF_SCHEMA, json_output=json_output)

    if json_output:
        typer.echo(json.dumps(report, indent=2))
    else:
        typer.echo(_render_perf_human(report))


def record_command(
    output: Path = typer.Option(
        ..., "--output", "-o",
        help="New local .mp4 file path to create; existing files are never overwritten.",
    ),
    device: str | None = typer.Option(
        None, "--device", "--serial", "-s",
        help="Exact ADB transport from `adapt devices` (required; recording acts on the device).",
    ),
    duration: int = typer.Option(
        DEFAULT_RECORD_SECONDS, "--duration", "--seconds",
        help=f"Recording time limit in seconds ({MIN_RECORD_SECONDS}-{MAX_RECORD_SECONDS}).",
    ),
    bit_rate: int = typer.Option(
        DEFAULT_BIT_RATE, "--bit-rate",
        help=f"Video bit rate in bits per second ({MIN_BIT_RATE}-{MAX_BIT_RATE}).",
    ),
    package: str | None = typer.Option(
        None, "--package",
        help="Optional application ID being tested (screenrecord captures the entire visible screen).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON object with `schema` on stdout."),
) -> None:
    """Record a bounded 1-60 s MP4 video of one device's screen without overwriting local files."""
    adb_path, target = _resolve_cli_device(
        device=device, acts_on_device=True, schema=RECORD_SCHEMA, json_output=json_output
    )
    try:
        report = record_screen(
            adb_path,
            target,
            output,
            duration_s=duration,
            bit_rate=bit_rate,
            package=package,
            runner=_cli_runner(adb_path),
        )
    except KeyboardInterrupt:
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "schema": RECORD_SCHEMA,
                        "ok": False,
                        "status": "cancelled",
                        "error": "Recording interrupted; temporary device file cleanup was attempted.",
                    },
                    indent=2,
                )
            )
        else:
            typer.echo("Recording cancelled; temporary device file cleanup was attempted.", err=True)
        raise typer.Exit(code=130) from None
    except (AppEvidenceError, DetectionError, SafetyError, UnsafeAdbServerError) as exc:
        _handle_evidence_error(exc, schema=RECORD_SCHEMA, json_output=json_output)

    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return

    lines = [
        "ADAPT / SCREEN RECORDING",
        f"Device: {report['device']}" + (f"   Package: {report['package']}" if report["package"] else ""),
        f"Saved: {report['output_path']} ({report['bytes']} bytes, {report['duration_s']} s, {report['bit_rate']} bps)",
        f"SHA-256: {report['sha256']}",
        f"Device temp cleanup: {'deleted' if report['remote_cleaned_up'] else 'unconfirmed'}",
        f"Privacy: {report['privacy']}",
    ]
    typer.echo("\n".join(lines))


__all__ = [
    "crash_command",
    "perf_command",
    "record_command",
]
