"""`adapt input text` and the phone grouping shown by `adapt devices`.

Both run adb only through ADAPT's argv safety check and the port-5037 preflight, and import
nothing from the MCP SDK, so they work without the `mcp` extra.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import typer

from adapt_adb import device_groups, failure_report, keys as input_keys, type_helper
from adapt_adb.adb import AdbProbeError, _transport_kind, enrich_devices_long, get_connected_devices, resolve_adb
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.failure_report import FailureContext, emit_failure
from adapt_adb.input_text import MAX_PACED_TYPE_CHARS, MAX_TYPE_CHAR_DELAY_MS, plan_input_text, unmappable_characters, unmappable_message
from adapt_adb.safety import SafetyError, validate_adb_args

MAX_STDIN_CHARS = 2000

input_app = typer.Typer(help="Type text or press keys on a phone.")

_TEXT_DECODE: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"}


def _run(adb_path: Path, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    validate_adb_args(args)
    return subprocess.run([str(adb_path), *args], capture_output=True, check=False, timeout=timeout, **_TEXT_DECODE)


def _run_helper(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Run one adb command for ADAPT's typing helper, after the usual safety check."""
    validate_adb_args(argv[1:])
    return subprocess.run(argv, **kwargs)


def _probe_serial(adb_path: Path, transport: str) -> str | None:
    try:
        proc = _run(adb_path, ["-s", transport, "shell", "getprop", "ro.serialno"], timeout=5)
    except (SafetyError, subprocess.SubprocessError, OSError):
        return None
    return (proc.stdout or "").strip() or None if proc.returncode == 0 else None


def grouped_devices(adb_path: Path, *, requested: str | None = None) -> list[dict[str, Any]]:
    """The listing with `phone`, `same_phone_as` and `preferred` (the 5037 preflight must have run)."""
    devices = [
        {"device": d["serial"], "state": d["state"], "transport": _transport_kind(d["serial"]),
         "model": d.get("model", ""), "product": d.get("product", "")}
        for d in _with_metadata(adb_path, get_connected_devices(adb_path, server_checked=True))
    ]
    to_probe = device_groups.needs_probe(devices)
    if requested and not any(d["device"] == requested for d in devices):
        to_probe = [d["device"] for d in devices if d["state"] == "device" and d["transport"] == "tcp"
                    and device_groups.mdns_hardware_serial(d["device"]) is None]
    return device_groups.annotate_device_groups(devices, {name: _probe_serial(adb_path, name) for name in to_probe})


def _with_metadata(adb_path: Path, identities: list[dict[str, str]]) -> list[dict[str, str]]:
    try:
        proc = _run(adb_path, ["devices", "-l"], timeout=10)
    except (SafetyError, subprocess.SubprocessError, OSError):
        return identities
    return enrich_devices_long(identities, proc.stdout or "") if proc.returncode == 0 else identities


def same_phone_lines(devices: list[dict[str, Any]]) -> list[str]:
    """Human lines naming each phone that is listed under more than one transport."""
    lines: list[str] = []
    seen: set[str] = set()
    for item in devices:
        phone = item.get("phone")
        if not item.get("same_phone_as") or phone in seen:
            continue
        seen.add(phone)
        members = [d for d in devices if d.get("phone") == phone]
        names = ", ".join(d["device"] + (" (preferred)" if d.get("preferred") else "") for d in members)
        lines.append(f"  {item.get('model') or 'Phone'} {phone}: {names}")
    if lines:
        lines.insert(0, "Same phone, more than one transport (any of these names, or the serial, works with -s):")
    return lines


def _ctx(**kw: Any) -> FailureContext:
    return FailureContext.from_runtime(command="input text", **kw)


@input_app.command("text")
def input_text_command(
    text: str | None = typer.Argument(None, help="Printable single-line text, typed literally. Quotes, $, ;, &, |, \\ and %s need no escaping. Put `--` before text that starts with `-`."),
    serial: str = typer.Option(..., "--serial", "-s", help="The phone: an adb transport name from `adapt devices`, or its hardware serial."),
    char_delay_ms: int = typer.Option(0, "--char-delay-ms", help=f"Send one character per call with this pause (0-{MAX_TYPE_CHAR_DELAY_MS} ms; at most {MAX_PACED_TYPE_CHARS} characters). For terminal or IME-heavy apps that drop or double fast input; 250 is a good start."),
    from_stdin: bool = typer.Option(False, "--stdin", help="Read the text from standard input instead, so it stays out of your shell history. One line end at its end is dropped."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON document on stdout."),
) -> None:
    """Type text into the focused field, quoted so it arrives exactly. Emoji and other text Android cannot type are pasted."""

    def fail(message: str, failure_id: str | None, code: int = 1, **extra: Any) -> None:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": message, **extra}))
        else:
            typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
            if failure_id:
                emit_failure(failure_id, _ctx())
        raise typer.Exit(code=code)

    if from_stdin == (text is not None):
        fail("Pass the text as an argument, or use --stdin to read it from standard input.", None)
    if from_stdin:
        text = sys.stdin.read(MAX_STDIN_CHARS + 3).removesuffix("\n").removesuffix("\r")
        if len(text) > MAX_STDIN_CHARS:
            fail(f"Standard input holds more than {MAX_STDIN_CHARS} characters; nothing was sent.", None)
    try:
        chunks, escaped, delay = plan_input_text(text, char_delay_ms)
    except ValueError as exc:
        fail(str(exc), None)
    adb_path = resolve_adb()
    if adb_path is None:
        fail("adb binary not found. Run 'adapt setup'.", "adb.not_found")
    try:
        preflight_adb_server(adb_path, ["devices"])
    except UnsafeAdbServerError as exc:
        fail(str(exc), failure_report.classify(exc), code=3)
    try:
        devices = grouped_devices(adb_path, requested=serial)
    except AdbProbeError as exc:
        fail("ADB device enumeration failed; target state is unknown.", failure_report.classify(exc))
    target = device_groups.resolve_device_name(serial, devices)
    match = next((d for d in devices if d["device"] == target), None)
    if match is None or match.get("state") != "device":
        fail(f"No ready device named '{serial}'. Run `adapt devices`.", "device.not_found")
    sent = 0
    for index, (chunk, arg) in enumerate(zip(chunks, escaped)):
        if index and delay:
            time.sleep(delay / 1000)
        try:
            proc = _run(adb_path, ["-s", target, "shell", "input", "text", arg])
        except SafetyError:
            fail("ADAPT's safety rules refused the command; nothing was sent.", "input.adb_args_refused")
        except (subprocess.SubprocessError, OSError):
            fail("adb did not finish the input command.", "adb.timeout", typed_chars=sent)
        if proc.returncode != 0:
            untypable = unmappable_characters(chunk, proc.stderr)
            advice = None
            failure_id = "input.text_unmappable" if untypable else None
            if untypable and not delay:
                try:
                    pasted = type_helper.paste(adb_path, target, text[sent:], runner=_run_helper, spawn=_run_helper)
                except SafetyError:
                    fail("ADAPT's safety rules refused the command.", "input.adb_args_refused", typed_chars=sent)
                except type_helper.TypeHelperError as exc:
                    fail(str(exc), exc.failure_id, typed_chars=sent)
                if pasted["status"] == "ok":
                    result = {"ok": True, "device": target, "n": len(text), "calls": index + 1, "char_delay_ms": delay,
                              "pasted": True, "clipboard_restored": pasted["clipboard_restored"]}
                    note = "" if pasted["clipboard_restored"] else f" {type_helper.CLIPBOARD_LEFT}"
                    typer.echo(json.dumps(result) if json_output else
                               f"Entered {len(text)} characters on {target} by pasting.{note}")
                    return
                advice = type_helper.paste_message(pasted)
                if pasted["status"] == "failed":
                    failure_id = "input.paste_failed"
            fail(
                unmappable_message(untypable, advice) if untypable else "Android's input command failed.",
                failure_id,
                typed_chars=sent,
            )
        sent += len(chunk)
    result = {"ok": True, "device": target, "n": len(text), "calls": len(escaped), "char_delay_ms": delay}
    typer.echo(json.dumps(result) if json_output else f"Typed {len(text)} characters on {target} in {len(escaped)} call(s).")


@input_app.command("key")
def input_key_command(
    keys: list[str] = typer.Argument(..., help="Key names or combinations such as TAB, DPAD_UP, or CTRL+C."),
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name or hardware serial."),
    repeat: int = typer.Option(1, "--repeat", help="Repeat the entire sequence."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON document."),
) -> None:
    """Press a sequence of keys on an explicitly selected phone."""
    def fail(message: str, failure_id: str, code: int = 1, **details: Any) -> None:
        if json_output:
            typer.echo(json.dumps({"ok": False, "message": message, "failure_id": failure_id, **details}))
        else:
            typer.secho(message, fg=typer.colors.RED, err=True)
            emit_failure(failure_id, FailureContext.from_runtime(command="input key"))
        raise typer.Exit(code=code)

    names = [key.upper() for key in keys]
    try:
        commands = input_keys.plan(names, repeat)
    except input_keys.KeyInputError as exc:
        fail(str(exc), exc.failure_id)
    adb_path = resolve_adb()
    if adb_path is None:
        fail("ADB was not found. Run 'adapt doctor'.", "adb.not_found")
    try:
        preflight_adb_server(adb_path, ["devices"])
        devices = grouped_devices(adb_path, requested=serial)
        target = device_groups.resolve_device_name(serial, devices)
        if not any(device["device"] == target and device["state"] == "device" for device in devices):
            fail("The selected phone is unavailable. Run 'adapt devices'.", "device.not_found")
        result = input_keys.send(
            commands,
            lambda args: _run(adb_path, ["-s", target, "shell", *args], timeout=10),
            lambda _: "Android's key input command failed.",
            lambda codes: type_helper.press(adb_path, target, codes, runner=_run_helper, spawn=_run_helper),
        )
    except (AdbProbeError, SafetyError, subprocess.SubprocessError, OSError) as exc:
        fail("ADAPT could not finish the key operation.", failure_report.classify(exc))
    if "error" in result:
        failure_id = "input.key_combination_unsupported" if result["error"] == "key_combination_unsupported" else "adb.exec_failed"
        fail(result["message"], failure_id, presses_sent=result["presses_sent"])
    typer.echo(json.dumps({**result, "device": target}) if json_output else f"Sent {result['presses_sent']} key presses.")
