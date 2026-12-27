"""`adapt mirror`: show one device's own screen in a scrcpy window, for phones, tablets and watches.

Without `--yes` it only previews. It mirrors the main display as it is; `adapt desktop` and
`adapt dex` own separate app displays and Samsung DeX.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import IO, Any

import typer

from adapt_adb import desktop
from adapt_adb.device_state import DetectionError, probe
from adapt_adb.dex import DexError, resolve_scrcpy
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

MIN_API = 21
MIN_SCRCPY = (2, 0, 0)
STARTUP_SECONDS = 4.0  # scrcpy reports a refused device, codec or window within this time
FORM_FACTORS = ("watch", "tablet", "tv", "automotive")


def _client(explicit: Path | None) -> tuple[Path, str]:
    client = resolve_scrcpy(explicit)
    version = probe([str(client), "--version"])
    match = re.search(r"\bscrcpy\s+v?(\d+)\.(\d+)(?:\.(\d+))?\b", version["value"] or "", re.IGNORECASE)
    if version["status"] != "observed" or not match:
        raise tagged(DetectionError("scrcpy version could not be verified."), "scrcpy.version_unverified")
    parsed = tuple(int(part or 0) for part in match.groups())
    if parsed < MIN_SCRCPY:
        raise tagged(DetectionError("Mirroring requires scrcpy 2.0 or newer."), "scrcpy.too_old")
    return client, ".".join(map(str, parsed))


def _error_text(stream: IO[bytes]) -> str | None:
    """The last ERROR lines scrcpy printed, bounded and printable. Other lines can name other devices."""
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - 8192))
    lines = [line.strip() for line in stream.read().decode("utf-8", "replace").splitlines() if "ERROR" in line]
    text = "".join(char if char.isprintable() else " " for char in " / ".join(lines[-3:]))
    return text[:400] or None


def launch(argv: list[str], adb: Path) -> int:
    """Start scrcpy, and return its process ID once it has outlived its start-up checks."""
    return launch_process(argv, adb).pid


def launch_process(argv: list[str], adb: Path) -> subprocess.Popen[bytes]:
    """Keep the process handle when the caller also owns closing this window."""
    env = {**os.environ, "ADB": str(adb)}
    detach: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as errors:
        try:
            child = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, **detach)
        except OSError as exc:
            raise tagged(DetectionError("The scrcpy window could not start."), "scrcpy.mirror_ended") from exc
        try:
            code = child.wait(timeout=STARTUP_SECONDS)
        except subprocess.TimeoutExpired:
            return child
        detail = _error_text(errors)
    raise tagged(DetectionError(f"scrcpy ended right after starting (exit {code})." + (f" It said: {detail}" if detail else "")),
                 "scrcpy.mirror_ended")


@operation("Preparing the screen mirror")
def mirror(serial: str, *, yes: bool = False, view_only: bool = False, scrcpy: Path | None = None) -> dict[str, Any]:
    adb = desktop._adb(serial)
    shell = [str(adb), "-s", serial, "shell", "getprop"]
    sdk = probe([*shell, "ro.build.version.sdk"])
    if sdk["status"] != "observed" or not re.fullmatch(r"[0-9]{1,3}", sdk["value"]):
        raise tagged(DetectionError("The device did not report its Android version; nothing was started."),
                     query_failure_id(sdk["status"], "scrcpy.mirror_ended"))
    if int(sdk["value"]) < MIN_API:
        raise tagged(DetectionError(f"Mirroring requires Android 5 (API {MIN_API}) or newer."), "scrcpy.mirror_ended")
    model = probe([*shell, "ro.product.model"])["value"] or ""
    traits = (probe([*shell, "ro.build.characteristics"])["value"] or "").split(",")
    name = re.sub(r"[^A-Za-z0-9 ._()+-]", "", model).strip()[:60]
    client, version = _client(scrcpy)

    argv = [str(client), "-s", serial, "--no-audio", "--window-title", f"ADAPT Mirror - {name}" if name else "ADAPT Mirror"]
    if view_only:
        argv.append("--no-control")
    report = {"schema_version": 1, "serial": serial, "model": name or None, "api": int(sdk["value"]),
              "form_factor": next((kind for kind in FORM_FACTORS if kind in traits), "phone_or_unreported"),
              "control": not view_only, "scrcpy_version": version, "argv": argv}
    if not yes:
        return {**report, "status": "preview",
                "note": "Nothing was started. Add --yes to open the window."
                        + ("" if view_only else " Clicks and keys in it act on the device; --view-only prevents that.")}

    return {**report, "status": "mirroring", "pid": launch(argv, adb), "stream_health": "not_verified",
            "note": "scrcpy is running. Close its window to stop. ADAPT does not check the picture."}


def mirror_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target from adapt devices."),
    view_only: bool = typer.Option(False, "--view-only", help="Show the screen without sending clicks or keys."),
    scrcpy: Path | None = typer.Option(None, "--scrcpy", help="Explicit scrcpy executable path."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Open the window. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Show and control one device's screen in a window: phone, tablet or watch."""
    context = FailureContext.from_runtime(command=current_command())
    try:
        report = mirror(serial, yes=yes, view_only=view_only, scrcpy=scrcpy)
    except (DetectionError, DexError) as exc:
        failure_id = classify(exc, area="dex")
        if json_output:
            typer.echo(json.dumps(attach_failure({"status": "refused", "error": str(exc)}, failure_id, context)))
        else:
            typer.echo(f"Error: {exc}", err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return
    typer.echo(f"ADAPT / MIRROR\nStatus: {report['status']}\nDevice: {report['model'] or 'unknown'} (API {report['api']}, {report['form_factor']})")
    if report["status"] == "preview":
        typer.echo("Process arguments: " + json.dumps(report["argv"]))
    typer.echo(report["note"])
