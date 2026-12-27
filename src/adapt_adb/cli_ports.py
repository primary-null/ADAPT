"""`adapt ports`: list, open and close port links between a phone and your computer."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from typing import Any

import typer

from adapt_adb import cli_input, device_groups, failure_report, ports
from adapt_adb.adb import AdbProbeError, resolve_adb
from adapt_adb.doctor import preflight_adb_server
from adapt_adb.failure_report import FailureContext, emit_failure
from adapt_adb.safety import SafetyError

ports_app = typer.Typer(help="List, open and close port links between a phone and your computer.")

_SERIAL = typer.Option(..., "--serial", "-s", help="Exact transport name or hardware serial.")
_JSON = typer.Option(False, "--json", help="Emit one JSON document.")


def _fail(command: str, message: str, failure_id: str | None, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps({"ok": False, "message": message, "failure_id": failure_id}))
    else:
        typer.secho(message, fg=typer.colors.RED, err=True)
        if failure_id:
            emit_failure(failure_id, FailureContext.from_runtime(command=command))
    raise typer.Exit(code=1)


def _on_phone(command: str, serial: str, json_output: bool, work: Any) -> tuple[str, Any]:
    """Resolve the named phone, then `work(run, transport)`."""
    adb_path = resolve_adb()
    if adb_path is None:
        _fail(command, "ADB was not found. Run 'adapt doctor'.", "adb.not_found", json_output)
    try:
        preflight_adb_server(adb_path, ["devices"])
        devices = cli_input.grouped_devices(adb_path, requested=serial)
        target = device_groups.resolve_device_name(serial, devices)
        if not any(d["device"] == target and d["state"] == "device" for d in devices):
            _fail(command, "The selected phone is unavailable. Run 'adapt devices'.", "device.not_found", json_output)
        return target, work(lambda args: cli_input._run(adb_path, args, timeout=10), target)
    except ports.PortLinkError as exc:
        _fail(command, str(exc), exc.failure_id, json_output)
    except (AdbProbeError, SafetyError, subprocess.SubprocessError, OSError) as exc:
        _fail(command, "ADAPT could not finish the port operation.", failure_report.classify(exc), json_output)
    raise AssertionError("unreachable")


@ports_app.command("list")
def list_command(serial: str = _SERIAL, json_output: bool = _JSON) -> None:
    """List a phone's port links and say which ones ADAPT opened."""
    target, links = _on_phone("ports list", serial, json_output, ports.read_links)
    mine = ports.recorded()
    rows = [{**asdict(link), "by_adapt": link in mine} for link in links]
    if json_output:
        typer.echo(json.dumps({"ok": True, "device": target, "links": rows}))
        return
    for row in rows:
        typer.echo(f"{ports.describe(row)}{' (opened by ADAPT)' if row['by_adapt'] else ''}")
    if not rows:
        typer.echo("This phone has no port links.")


@ports_app.command("open")
def open_command(
    direction: str = typer.Argument(..., help="forward: a port on your computer reaches the phone. reverse: a port on the phone reaches your computer."),
    port: int = typer.Argument(..., help="The port to open, 1-65535."),
    target_port: int | None = typer.Argument(None, help="The port on the other side (default: the same number)."),
    serial: str = _SERIAL,
    json_output: bool = _JSON,
) -> None:
    """Open one TCP port link. A port that is already linked is left alone."""
    other = port if target_port is None else target_port
    if direction not in ports.DIRECTIONS or not ports.valid_port(port) or not ports.valid_port(other):
        _fail("ports open", "Use `forward` or `reverse` and ports from 1 to 65535.", None, json_output)
    target, result = _on_phone(
        "ports open", serial, json_output, lambda run, device: ports.open_link(run, device, direction, port, other))
    if json_output:
        typer.echo(json.dumps({"ok": True, "device": target, **result}))
    else:
        typer.echo(f"{'Opened' if result['opened'] else 'Already open'}: {ports.describe(result['link'])}.")


@ports_app.command("close")
def close_command(
    serial: str = _SERIAL,
    port: int | None = typer.Option(None, "--port", help="Close only the link listening on this port."),
    json_output: bool = _JSON,
) -> None:
    """Close the port links ADAPT opened on this phone; links from other programs stay."""
    target, result = _on_phone("ports close", serial, json_output, lambda run, device: ports.close_links(run, device, port))
    if json_output:
        typer.echo(json.dumps({"ok": not result["failed"], "device": target, **result}))
    else:
        for link in result["closed"]:
            typer.echo(f"Closed: {ports.describe(link)}.")
        for link in result["failed"]:
            typer.secho(f"Still open: {ports.describe(link)}.", fg=typer.colors.RED, err=True)
        if not result["closed"] and not result["failed"]:
            typer.echo("ADAPT has no open port links on this phone.")
    if result["failed"]:
        raise typer.Exit(code=1)
