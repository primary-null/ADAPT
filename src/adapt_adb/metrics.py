"""A local, opt-out log of MCP tool calls: which tool, whether it failed and why, how long it took.

One JSON line per call is appended to `<state dir>/metrics/calls.jsonl`. `adapt stats` reads it.
Nothing is ever sent anywhere: this module has no network code and imports no network module.

Each line has exactly these fields (see `docs/metrics.md`):

    ts            UTC time, ISO 8601, second precision ("2026-12-17T10:04:05Z")
    tool          the MCP tool name ("unknown" for a name the server does not have)
    ok            true when the result was not an error
    error         the result's `error` code, or null
    failure_id    the result's `failure.id`, or null
    duration_ms   whole milliseconds the call took
    api_version   the MCP tool API version (`adapt_adb.mcp.api_version.API_VERSION`)
    session       a random id made once per process; derived from nothing
    device_model  the phone model, only if this process already knows it (else null)
    android_sdk   the phone's Android API level, only if already known (else null)
    adapt_version the ADAPT package version
    invalid_args  for an `invalid_params` error, the names of the arguments that were wrong, as the
                  tool's own schema spells them ("unknown" for any other name); else null

Never recorded: argument values, typed text, screen or UI text, logs, package names, file paths,
serials, IP addresses, host names or user names. Every field is either produced here or checked
against a strict pattern, so a value carrying such data is dropped (null, "other" or "unknown"),
never written. An argument name is written only when the tool's schema has it, so a name a caller
made up never is. The device serial a caller passes is used only as an in-memory cache key.

Device facts come from a small per-process cache. The MCP server notes the model in adb's own
device list whenever a call uses a phone; successful `list_devices`, `device_info` and `app_state`
results add models and API levels (`record_tool_call` does this itself). No adb command is ever run
to find them. A call that used several phones carries a fact only if they all share it.

Writes: the file is opened in append mode and each line is one `os.write` call, so lines from
several ADAPT processes do not interleave in practice (each line is far below the size the OS
writes atomically for appends on local disks). When the file would pass 2 MB it is renamed to
`calls.1.jsonl` (replacing the older one), so at most about 4 MB is kept. Two processes rotating
at the same moment can lose the older file's lines; that is accepted for a local usage log.

A failure to record (disk full, folder not writable) never affects the tool call: it is
swallowed and counted in `write_failures()`.

Opt out with `ADAPT_METRICS=0` (also `off`, `false`, `no`). `ADAPT_STATE_DIR` replaces ADAPT's
per-user state folder (the file is then `$ADAPT_STATE_DIR/metrics/calls.jsonl`).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_OPT_OUT = "ADAPT_METRICS"
ENV_STATE_DIR = "ADAPT_STATE_DIR"
OFF_VALUES = frozenset({"0", "off", "false", "no"})
MAX_BYTES = 2 * 1024 * 1024
CALLS_FILE = "calls.jsonl"
ROTATED_FILE = "calls.1.jsonl"
FIELDS = (
    "ts", "tool", "ok", "error", "failure_id", "duration_ms", "api_version", "session",
    "device_model", "android_sdk", "adapt_version", "invalid_args",
)
MAX_INVALID_ARGS = 8
UNKNOWN_ARGUMENT = "unknown"

# Strict shapes: anything else is not written as given.
_TOOL_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Error codes are snake_case words; failure ids must be ids ADAPT's failure guide defines.
_ERROR_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,47}")
_VERSION_RE = re.compile(r"[0-9A-Za-z.+_-]{1,40}")
# A model name that looks like an address or a serial-ish transport is dropped.
_ADDRESS_RE = re.compile(r"\d{1,3}(\.\d{1,3}){3}|:\d{2,5}|_adb-tls")
_MAX_PARSE_CHARS = 4 * 1024 * 1024
_MAX_CACHED_DEVICES = 64

_SESSION = secrets.token_hex(8)
_LOCK = threading.Lock()
_DEVICE_FACTS: dict[str, tuple[str | None, int | None]] = {}
_write_failures = 0


def session_id() -> str:
    """This process's random session id (made at import, never derived from anything)."""
    return _SESSION


def write_failures() -> int:
    """How many records this process failed to write (they were dropped silently)."""
    return _write_failures


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """False when `ADAPT_METRICS` is 0/off/false/no.

    Also false inside a pytest run unless `ADAPT_STATE_DIR` is set, so test suites that call the
    MCP dispatcher never write to the developer's real log.
    """
    env = os.environ if environ is None else environ
    if str(env.get(ENV_OPT_OUT, "")).strip().lower() in OFF_VALUES:
        return False
    if env.get("PYTEST_CURRENT_TEST") and not env.get(ENV_STATE_DIR):
        return False
    return True


def state_root(environ: Mapping[str, str] | None = None) -> Path:
    """ADAPT's per-user state folder: `ADAPT_STATE_DIR`, else `%LOCALAPPDATA%\\adapt` on Windows,
    else `$XDG_STATE_HOME/adapt` (default `~/.local/state/adapt`), as dev-options snapshots use."""
    env = os.environ if environ is None else environ
    override = str(env.get(ENV_STATE_DIR, "")).strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        root = Path(env.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        root = Path(env.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return root / "adapt"


def metrics_dir(environ: Mapping[str, str] | None = None) -> Path:
    return state_root(environ) / "metrics"


def log_files(environ: Mapping[str, str] | None = None) -> tuple[Path, Path]:
    """(current file, rotated older file). Either may not exist."""
    folder = metrics_dir(environ)
    return folder / CALLS_FILE, folder / ROTATED_FILE


# ---------------------------------------------------------------------------
# Device facts cache (memory only)
# ---------------------------------------------------------------------------

def _clean_model(model: Any) -> str | None:
    if not isinstance(model, str):
        return None
    text = " ".join(model.split())
    if not text or text.lower() == "unknown" or not _MODEL_RE.fullmatch(text) or _ADDRESS_RE.search(text):
        return None
    # adb's device list prints "Pixel_8_Pro" and "SM_S938U" for "Pixel 8 Pro" and "SM-S938U".
    # Only a name that passed the checks above is respelled: they look at the text as given.
    return re.sub(r"^SM (?=[A-Z]\d)", "SM-", " ".join(text.replace("_", " ").split()))


def _same_model(one: str, other: str) -> bool:
    """adb replaces the punctuation in a model name, so only letters and digits are compared."""
    return re.sub(r"[^a-z0-9]", "", one.lower()) == re.sub(r"[^a-z0-9]", "", other.lower())


def _clean_sdk(sdk: Any) -> int | None:
    if isinstance(sdk, bool):
        return None
    if isinstance(sdk, str) and sdk.strip().isdigit():
        sdk = int(sdk.strip())
    return sdk if isinstance(sdk, int) and 1 <= sdk <= 999 else None


def note_device_facts(model: Any, sdk: Any, *, device: str | None = None) -> None:
    """Remember a phone's model and API level for later records in this process.

    `device` (the transport serial) is only the in-memory key; it is never written. Without it the
    facts are stored under "" and used only when a call names no device. A fact that is missing here
    keeps its known value, unless the model shows that the serial now belongs to another phone.
    """
    new_model, new_sdk = _clean_model(model), _clean_sdk(sdk)
    if new_model is None and new_sdk is None:
        return
    key = device if isinstance(device, str) else ""
    with _LOCK:
        old_model, old_sdk = _DEVICE_FACTS.get(key, (None, None))
        if new_model is None or old_model is None or _same_model(new_model, old_model):
            # The phone's own spelling (it comes with the API level) wins over adb's.
            if new_model is None or (old_model is not None and new_sdk is None):
                new_model = old_model
            new_sdk = old_sdk if new_sdk is None else new_sdk
        facts = (new_model, new_sdk)
        if key not in _DEVICE_FACTS and len(_DEVICE_FACTS) >= _MAX_CACHED_DEVICES:
            _DEVICE_FACTS.pop(next(iter(_DEVICE_FACTS)))
        _DEVICE_FACTS[key] = facts


def note_device_info(payload: Any) -> None:
    """Fill the cache from a successful `device_info` result (`device`, `model`, `sdk`)."""
    if isinstance(payload, dict) and "error" not in payload:
        note_device_facts(payload.get("model"), payload.get("sdk"), device=payload.get("device"))


def _note_result(tool: str, data: dict[str, Any]) -> None:
    """Fill the cache from the results that already carry device facts."""
    if tool == "device_info":
        note_device_info(data)
    elif tool == "app_state":
        note_device_facts(None, data.get("api_level"), device=data.get("device"))
    elif tool == "list_devices" and isinstance(data.get("devices"), list):
        for item in data["devices"]:
            if isinstance(item, dict) and isinstance(item.get("device"), str):
                note_device_facts(item.get("model"), None, device=item["device"])


def device_facts_for(device: str | Iterable[str] | None) -> dict[str, Any]:
    """`{"device_model": ..., "android_sdk": ...}` from the cache (nulls when unknown).

    For several devices, a fact they do not share is null.
    """
    keys = [device] if isinstance(device, str) else [key for key in device or () if isinstance(key, str)]
    with _LOCK:
        facts = {_DEVICE_FACTS.get(key, (None, None)) for key in keys or [""]}
    models, sdks = {model for model, _ in facts}, {sdk for _, sdk in facts}
    return {"device_model": models.pop() if len(models) == 1 else None, "android_sdk": sdks.pop() if len(sdks) == 1 else None}


def clear_device_facts() -> None:
    with _LOCK:
        _DEVICE_FACTS.clear()


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def _payload_dict(payload: Any) -> tuple[dict[str, Any] | None, bool]:
    """(the JSON payload as a dict if one can be found, whether the result is flagged as an error).

    Accepts a plain dict, an MCP `CallToolResult` (its first text content is parsed), a
    `(image, meta)` tuple as `tool_screenshot` returns, or anything else (treated as success).
    """
    if isinstance(payload, dict):
        return payload, False
    if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[1], dict):
        return payload[1], payload[0] is None and "error" in payload[1]
    content = getattr(payload, "content", None)
    if isinstance(content, list):
        flagged = getattr(payload, "isError", False) is True
        for item in content:
            if getattr(item, "type", None) == "text" and isinstance(getattr(item, "text", None), str):
                text = item.text
                if len(text) > _MAX_PARSE_CHARS:
                    break
                try:
                    parsed = json.loads(text)
                except ValueError:
                    break
                return (parsed if isinstance(parsed, dict) else None), flagged
        return None, flagged
    return None, False


def _error_code(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and _ERROR_RE.fullmatch(value) else "other"


def _failure_id(value: Any) -> str | None:
    if value is None:
        return None
    try:
        from adapt_adb.failure_guide import GUIDES
    except Exception:  # pragma: no cover - the module is part of the package
        return "other"
    return value if isinstance(value, str) and value in GUIDES else "other"


def _invalid_args(tool: str, names: Any) -> list[str] | None:
    """The argument names to write: only names the tool's own schema has, else "unknown"."""
    if not isinstance(names, list) or not names:
        return None
    try:
        from adapt_adb.mcp.tools import TOOL_SCHEMAS
    except Exception:  # pragma: no cover - the module is part of the package
        return [UNKNOWN_ARGUMENT]
    known = next((schema["inputSchema"].get("properties", {}) for schema in TOOL_SCHEMAS if schema["name"] == tool), {})
    cleaned = [name if isinstance(name, str) and name in known else UNKNOWN_ARGUMENT for name in names]
    return list(dict.fromkeys(cleaned))[:MAX_INVALID_ARGS]


def _versions() -> tuple[str | None, str | None]:
    try:
        from adapt_adb import __version__ as adapt_version
    except Exception:  # pragma: no cover - the package always has it
        adapt_version = None
    try:
        from adapt_adb.mcp.api_version import API_VERSION as api
    except Exception:  # pragma: no cover
        api = None
    clean = lambda v: v if isinstance(v, str) and _VERSION_RE.fullmatch(v) else None  # noqa: E731
    return clean(api), clean(adapt_version)


def build_record(
    tool: str,
    payload: Any,
    duration_s: float,
    *,
    device_facts: Mapping[str, Any] | None = None,
    device: str | Iterable[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The record `record_tool_call` would write (no file access). Fills the device cache from
    results that carry device facts as a side effect."""
    data, flagged = _payload_dict(payload)
    error = _error_code(data.get("error")) if data is not None and "error" in data else None
    if error is None and flagged:
        error = "other"
    failure = data.get("failure") if data is not None else None
    failure_id = _failure_id(failure.get("id")) if isinstance(failure, dict) else None
    name = tool if isinstance(tool, str) and _TOOL_RE.fullmatch(tool) and error != "unknown_tool" else "unknown"
    if error is None and data is not None:
        _note_result(name, data)
    if device_facts is not None:
        facts = {"device_model": _clean_model(device_facts.get("device_model", device_facts.get("model"))),
                 "android_sdk": _clean_sdk(device_facts.get("android_sdk", device_facts.get("sdk")))}
    else:
        key = device if isinstance(device, str) or device else (data.get("device") if data is not None else None)
        facts = device_facts_for(key if isinstance(key, (str, list, tuple)) else None)
    try:
        duration_ms = max(0, int(round(float(duration_s) * 1000)))
    except (TypeError, ValueError, OverflowError):
        duration_ms = 0
    api, adapt_version = _versions()
    stamp = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    return {
        "ts": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": name,
        "ok": error is None,
        "error": error,
        "failure_id": failure_id,
        "duration_ms": duration_ms,
        "api_version": api,
        "session": _SESSION,
        "device_model": facts["device_model"],
        "android_sdk": facts["android_sdk"],
        "adapt_version": adapt_version,
        "invalid_args": _invalid_args(name, data.get("invalid_arguments")) if data is not None and error == "invalid_params" else None,
    }


def _append(line: bytes, environ: Mapping[str, str] | None) -> None:
    current, older = log_files(environ)
    current.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        try:
            size = current.stat().st_size
        except FileNotFoundError:
            size = 0
        if size and size + len(line) > MAX_BYTES:
            os.replace(current, older)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        fd = os.open(current, flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def record_tool_call(
    tool: str,
    payload: Any,
    duration_s: float,
    *,
    device_facts: Mapping[str, Any] | None = None,
    device: str | Iterable[str] | None = None,
) -> None:
    """Append one record for a finished MCP tool call. Never raises; never changes `payload`.

    `payload` may be the final payload dict, the `CallToolResult` the server returns (text content
    is parsed for `error` and `failure.id`; an image-only result counts as success), or a
    screenshot `(image, meta)` tuple. `device` is the serial the call targeted (or several), used
    only to look up cached device facts; `device_facts` (`device_model`/`android_sdk`) overrides it.

    The MCP server calls this from `_dispatch_and_record` in `mcp/server.py`, which covers every path,
    including early refusals and screenshots.
    """
    global _write_failures
    try:
        if not enabled():
            return
        record = build_record(tool, payload, duration_s, device_facts=device_facts, device=device)
        line = (json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        _append(line, None)
    except Exception:
        with _LOCK:
            _write_failures += 1


# ---------------------------------------------------------------------------
# Reading (used by `adapt stats`)
# ---------------------------------------------------------------------------

def read_records(environ: Mapping[str, str] | None = None) -> tuple[list[dict[str, Any]], int]:
    """All records from the rotated file then the current one, and how many lines were skipped
    because they were not valid records."""
    records: list[dict[str, Any]] = []
    skipped = 0
    for path in reversed(log_files(environ)):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                skipped += 1
                continue
            if not _valid_record(item):
                skipped += 1
                continue
            records.append(item)
    return records, skipped


def _valid_record(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("ts"), str)
        and parse_ts(item["ts"]) is not None
        and isinstance(item.get("tool"), str)
        and isinstance(item.get("ok"), bool)
        and isinstance(item.get("duration_ms"), int)
        and not isinstance(item.get("duration_ms"), bool)
    )


def parse_ts(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def clear_files(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Delete the two metrics files (nothing else). Returns the ones that were removed."""
    removed = []
    for path in log_files(environ):
        try:
            path.unlink()
            removed.append(path)
        except FileNotFoundError:
            continue
    return removed
