"""Read adb's structured (protobuf text) status: devices, server and mDNS services.

Newer Platform-Tools can describe their own state as protobuf text:
`adb server-status`, `adb track-devices --proto-text` and
`adb mdns track-services --proto-text`. The two `track-*` commands never exit, so this
module reads one snapshot within a deadline and ends the client process it started.
Ending that client does not touch the shared adb server.

Every one of these commands is an ordinary adb client: it would start a missing server and
replace a mismatched one. **Callers must run `doctor.preflight_adb_server` first** and must
not call these functions when it refuses.

All readers fail soft. `None` means "this adb could not say" (an older adb, a timeout, or
output this parser does not recognise), never "there are no devices". Callers keep their
existing behaviour in that case.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

READ_TIMEOUT_SECONDS = 3.0
IDLE_SECONDS = 0.4
MAX_OUTPUT_BYTES = 256 * 1024
MAX_DEPTH = 8

_TOKEN_RE = re.compile(
    r'\s*(?:(?P<string>"(?:[^"\\\n]|\\.)*")|(?P<punct>[{}:])|(?P<word>[A-Za-z0-9_.+\-]+))', re.DOTALL
)
_FRAME_LENGTH_RE = re.compile(rb"[0-9A-Fa-f]{4}")
_ESCAPES = {"n": 10, "r": 13, "t": 9, '"': 34, "'": 39, "\\": 92}

Spawn = Callable[..., Any]


class ProtoTextError(ValueError):
    """The text is not the protobuf text subset adb prints."""

    failure_id = "adb.enumeration_failed"


def _unescape(body: str) -> str:
    """Decode a protobuf text string: C escapes and octal bytes, read as UTF-8."""
    out = bytearray()
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\":
            out += char.encode("utf-8")
            i += 1
            continue
        octal = re.match(r"[0-7]{1,3}", body[i + 1:i + 4])
        if octal:
            out.append(int(octal.group(0), 8) & 0xFF)
            i += 1 + len(octal.group(0))
            continue
        code = _ESCAPES.get(body[i + 1:i + 2])
        if code is None:
            raise ProtoTextError("Unsupported escape in adb status text")
        out.append(code)
        i += 2
    return out.decode("utf-8", errors="replace")


def _scalar(word: str) -> Any:
    if word in {"true", "false"}:
        return word == "true"
    return int(word) if re.fullmatch(r"-?[0-9]{1,19}", word) else word


def parse_textproto(text: str) -> dict[str, list[Any]]:
    """Parse protobuf text into `{field: [values]}`; a field is always a list, as any may repeat.

    Strings become `str`, integers `int`, booleans `bool`, enum names stay `str` and nested
    messages become the same kind of dict.
    """
    tokens: list[tuple[str, str]] = []
    pos, end = 0, len(text.rstrip())
    while pos < end:
        match = _TOKEN_RE.match(text, pos)
        if match is None:
            raise ProtoTextError("Unrecognised adb status text")
        tokens.append((str(match.lastgroup), match.group(str(match.lastgroup))))
        pos = match.end()

    index = 0

    def message(depth: int) -> dict[str, list[Any]]:
        nonlocal index
        if depth > MAX_DEPTH:
            raise ProtoTextError("adb status text is nested too deeply")
        fields: dict[str, list[Any]] = {}
        while index < len(tokens):
            kind, value = tokens[index]
            if (kind, value) == ("punct", "}"):
                if depth == 0:
                    raise ProtoTextError("Unbalanced adb status text")
                index += 1
                return fields
            if kind != "word":
                raise ProtoTextError("Expected a field name in adb status text")
            name = value
            index += 1
            if index < len(tokens) and tokens[index] == ("punct", ":"):
                index += 1
            elif not (index < len(tokens) and tokens[index] == ("punct", "{")):
                raise ProtoTextError("Expected a value in adb status text")
            if index >= len(tokens):
                raise ProtoTextError("Truncated adb status text")
            kind, value = tokens[index]
            index += 1
            if (kind, value) == ("punct", "{"):
                fields.setdefault(name, []).append(message(depth + 1))
            elif kind == "string":
                fields.setdefault(name, []).append(_unescape(value[1:-1]))
            elif kind == "word":
                fields.setdefault(name, []).append(_scalar(value))
            else:
                raise ProtoTextError("Expected a value in adb status text")
        if depth:
            raise ProtoTextError("Truncated adb status text")
        return fields

    return message(0)


def first_frame(data: bytes) -> bytes | None:
    """The first length-prefixed frame of `track-devices`, or None while it is incomplete.

    The prefix is four hex digits. On Windows adb's stdout turns `\\n` into `\\r\\n` without
    changing the prefix, so line endings are normalised before counting.
    """
    body = data.replace(b"\r\n", b"\n")
    if len(body) < 4:
        return None
    if not _FRAME_LENGTH_RE.match(body):
        raise ProtoTextError("adb did not send a length-prefixed frame")
    length = int(body[:4], 16)
    return body[4:4 + length] if len(body) >= 4 + length else None


def read_stream_snapshot(
    argv: list[str],
    *,
    framed: bool,
    environ: Mapping[str, str] | None = None,
    timeout: float = READ_TIMEOUT_SECONDS,
    idle: float = IDLE_SECONDS,
    spawn: Spawn | None = None,
) -> bytes | None:
    """Start a never-ending adb client, return its first snapshot and end that client.

    `framed=True` returns exactly the first length-prefixed frame. `framed=False` returns what
    arrived before the output paused for `idle` seconds, because `mdns track-services` sends
    no length. Returns None when nothing usable arrived before `timeout`.
    """
    try:
        proc = (spawn or subprocess.Popen)(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(environ) if environ is not None else None,
        )
    except OSError:
        return None

    buffer = bytearray()
    changed = threading.Condition()
    finished = False

    def pump() -> None:
        nonlocal finished
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                with changed:
                    buffer.extend(chunk)
                    changed.notify_all()
                    if len(buffer) > MAX_OUTPUT_BYTES:
                        break
        except (OSError, ValueError):
            pass
        with changed:
            finished = True
            changed.notify_all()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    result: bytes | None = None
    try:
        with changed:
            while True:
                if len(buffer) > MAX_OUTPUT_BYTES:
                    return None
                if framed:
                    result = first_frame(bytes(buffer))
                    if result is not None or finished:
                        return result
                elif finished:
                    return bytes(buffer) or None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None if framed else (bytes(buffer) or None)
                wait = min(idle, remaining) if buffer and not framed else remaining
                if not changed.wait(wait) and buffer and not framed:
                    return bytes(buffer)
    except ProtoTextError:
        return None
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            pass
        reader.join(timeout=1)


def _first(message: Mapping[str, list[Any]], name: str, kind: type) -> Any:
    values = message.get(name) or []
    value = values[-1] if values else None
    if kind is int and isinstance(value, bool):
        return None
    if kind is str and isinstance(value, (int, bool)):
        return str(value)
    return value if isinstance(value, kind) else None


def parse_device_records(text: str) -> list[dict[str, Any]]:
    """Device records from `track-devices --proto-text` text (without the length prefix).

    `connection_type` is adb's own word: `USB`, `SOCKET` or None when it did not say. Speeds are
    Mbps; None means adb did not report one, which is normal for network devices.
    """
    records = []
    for item in parse_textproto(text).get("device", []):
        serial = _first(item, "serial", str) if isinstance(item, dict) else None
        if not serial:
            raise ProtoTextError("adb reported a device without a serial")
        connection = _first(item, "connection_type", str)
        records.append({
            "serial": serial,
            "state": _first(item, "state", str),
            "connection_type": connection if connection in {"USB", "SOCKET"} else None,
            "max_speed_mbps": _first(item, "max_speed", int) or None,
            "negotiated_speed_mbps": _first(item, "negotiated_speed", int) or None,
            "transport_id": _first(item, "transport_id", int),
        })
    return records


def read_device_records(
    adb: Path, *, environ: Mapping[str, str] | None = None, spawn: Spawn | None = None
) -> list[dict[str, Any]] | None:
    """One snapshot of adb's device table, or None if this adb cannot say. Preflight first."""
    data = read_stream_snapshot([str(adb), "track-devices", "--proto-text"], framed=True, environ=environ, spawn=spawn)
    if data is None:
        return None
    try:
        return parse_device_records(data.decode("utf-8", errors="replace"))
    except ProtoTextError:
        return None


_STATUS_FIELDS: dict[str, type] = {
    "version": str, "build": str, "usb_backend": str, "mdns_backend": str, "mdns_enabled": bool,
    "burst_mode": bool, "trace_level": str, "executable_absolute_path": str, "log_absolute_path": str,
}


def parse_server_status(text: str) -> dict[str, Any]:
    """The reported `adb server-status` fields ADAPT uses; a field adb left out is None.

    The key store and known-hosts paths are deliberately not returned.
    """
    message = parse_textproto(text)
    status = {name: _first(message, name, kind) for name, kind in _STATUS_FIELDS.items()}
    if status["version"] is None:
        raise ProtoTextError("adb server-status did not report a version")
    return status


def read_server_status(
    adb: Path, *, environ: Mapping[str, str] | None = None, timeout: float = READ_TIMEOUT_SECONDS,
    run: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """The running server's own status, or None if this adb cannot say. Preflight first."""
    try:
        proc = (run or subprocess.run)(
            [str(adb), "server-status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=timeout,
            env=dict(environ) if environ is not None else None,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0 or not proc.stdout or len(proc.stdout) > MAX_OUTPUT_BYTES:
        return None
    try:
        return parse_server_status(proc.stdout)
    except ProtoTextError:
        return None


def parse_mdns_services(text: str) -> list[dict[str, Any]]:
    """Wireless-debugging services from `mdns track-services --proto-text`.

    Keeps each instance's last record and drops addresses and host names, which no caller
    needs. `protocol_version` is the advertised `mdns_service_version` (for example `1` or
    `2.0`), or None when the phone did not advertise one.
    """
    body = re.sub(r"^\s*Services:\s*$", "", text.replace("\r\n", "\n"), flags=re.MULTILINE)
    message = parse_textproto(body)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for kind in ("tls", "pair", "tcp"):
        for wrapper in message.get(kind, []):
            for service in wrapper.get("service", []) if isinstance(wrapper, dict) else []:
                instance = _first(service, "instance", str) if isinstance(service, dict) else None
                if not instance:
                    continue
                found[(kind, instance)] = {
                    "kind": kind,
                    "instance": instance,
                    "model": _first(service, "product_model", str) or None,
                    "sdk_full": _first(service, "build_version_sdk_full", str) or None,
                    "protocol_version": _first(service, "mdns_service_version", str) or None,
                    "known_device": _first(wrapper, "known_device", bool),
                }
    return list(found.values())


def read_mdns_services(
    adb: Path, *, environ: Mapping[str, str] | None = None, spawn: Spawn | None = None
) -> list[dict[str, Any]] | None:
    """Services adb has discovered so far, or None if this adb cannot say. Preflight first.

    An empty list only means nothing was discovered yet; sleeping phones stop advertising.
    """
    data = read_stream_snapshot(
        [str(adb), "mdns", "track-services", "--proto-text"], framed=False, environ=environ, spawn=spawn
    )
    if data is None:
        return None
    try:
        return parse_mdns_services(data.decode("utf-8", errors="replace"))
    except ProtoTextError:
        return None


__all__ = [
    "ProtoTextError",
    "first_frame",
    "parse_device_records",
    "parse_mdns_services",
    "parse_server_status",
    "parse_textproto",
    "read_device_records",
    "read_mdns_services",
    "read_server_status",
    "read_stream_snapshot",
]
