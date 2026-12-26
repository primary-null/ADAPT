"""Read the named sources for the Developer Options catalog on one phone."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import typer

from adapt_adb import dev_catalog, dev_detect, dev_entries, dev_options, dev_profiles
from adapt_adb.progress import operation

STATES = {
    "set": "set",
    "not_set": "not set",
    "empty": "empty",
    "denied": "denied",
    "unreadable": "unreadable",
    "timed_out": "timed out",
    "not_readable": "not readable by ADAPT",
}
SKIP_REASONS = {
    "no_read_command": "No catalog read is available.",
    "host_command": "This requires a separate command on your computer.",
    "pipe_not_allowed": "This read requires a shell pipeline.",
    "unparseable": "The catalog read could not be parsed.",
    "needs_package": "This read needs a specific app.",
    "no_allowlisted_read": "ADAPT has no allowlisted read for this source.",
}
NOTE = "This report describes catalog sources. Menu visibility and effects are unknown."
# Only reviewed scalar tokens and parsed fields can reach the report.
PUBLIC_TOKENS = {
    "true", "false", "enabled", "disabled", "filtered", "full", "off", "on", "default",
    "none", "yes", "no", "auto", "custom", "null", "info", "verbose", "debug", "warn",
    "error", "silent", "v", "d", "i", "w", "e", "s", "visual", "bars", "show", "count",
    "hide", "srgb", "p3", "unicast", "broadcast", "unicast_and_broadcast", "header",
    "headers", "redact", "replace", "allow", "drop", "empty", "nostrips", "strip",
}
PRIVATE_KEYS = {
    "custom_bugreport_handler_app", "sysui_qs_tiles", "debug_app", "gpu_debug_app",
    "ro.product.model", "ro.product.device", "ro.build.fingerprint", "ro.product.manufacturer",
    "ro.product.brand", "ro.build.id", "ro.soc.model", "ro.csc.sales_code",
}
PRIVATE_VALUE_TYPES = ("package", "component", "tile list", "app name", "account", "network name", "device name")
OVERLAY_PRESET = r"[0-9]{1,5}x[0-9]{1,5}/[0-9]{1,5}(?:,(?:secure|own_content_only|should_show_system_decorations))*"


def _result(state: str, *, reason: str | None = None, value: str | None = None, hidden: bool = False) -> dict[str, Any]:
    return {"state": state, "reason": reason, "value": value, "hidden": hidden}


def _value(argv: list[str], text: str, value_type: str) -> dict[str, Any]:
    if argv[0] == "settings" and text == "null":
        return _result("not_set", reason="The phone uses its default for this setting.")
    if not text:
        reason = "getprop cannot distinguish an unset property from an empty one." if argv[0] == "getprop" else None
        return _result("empty", reason=reason)
    if argv[0] in {"settings", "getprop"}:
        if argv[-1] in PRIVATE_KEYS or any(word in value_type for word in PRIVATE_VALUE_TYPES):
            return _result("set", hidden=True)
        if len(text) <= dev_catalog.MAX_VALUE_CHARS:
            if dev_entries.plain_number(text) is not None:
                return _result("set", value=text)
            if argv[-1] == "overlay_display_devices" and re.fullmatch(rf"{OVERLAY_PRESET}(?:;{OVERLAY_PRESET})*", text):
                return _result("set", value=text)
        if (value_type.startswith("float") and text == "Infinity") or ("boolean" in value_type and text in {"true", "false"}):
            return _result("set", value=text)
        if value_type.startswith(("int", "long", "float")):
            return _result("unreadable", reason="The source returned an unexpected value format.")
        if text.casefold() in PUBLIC_TOKENS:
            return _result("set", value=text)
        return _result("set", hidden=True)

    value = None
    if argv[:2] == ["wm", "density"]:
        if parsed := dev_entries.parse_density([text]):
            value = f"Physical density: {parsed.extras['physical']}" if parsed.value == "default" else parsed.value
    elif argv[:2] == ["wm", "size"]:
        if re.fullmatch(r"Physical size: \d{1,5}x\d{1,5}(?:\nOverride size: \d{1,5}x\d{1,5})?", text):
            value = dev_catalog.bound_value([text])
    elif argv == ["getconf", "PAGE_SIZE"]:
        if text in {"4096", "16384", "65536"}:
            value = text
    elif argv[:3] == ["cmd", "overlay", "list"]:
        match = re.fullmatch(r"(?:android\n)?\s*(\[x\]|\[ \])\s+com\.android\.role\.notes\.enabled", text)
        if match:
            value = "enabled" if match[1] == "[x]" else "disabled"
    else:
        parser = {
            ("dumpsys", "battery"): dev_entries.parse_battery,
            ("dumpsys", "deviceidle", "get", "deep"): dev_entries.parse_doze,
            ("cmd", "uimode", "night"): dev_entries.parse_night,
            ("cmd", "netpolicy", "get", "restrict-background"): dev_entries.parse_netpolicy,
        }.get(tuple(argv))
        if parser and (parsed := parser([text])):
            value = parsed.extras.get("state", parsed.value)
    if value is None:
        return _result("unreadable", reason="The source returned an unexpected output format.")
    return _result("set", value=value)


def _read_part(read: dev_detect.Reader, argv: list[str], skipped: str | None, value_type: str) -> dict[str, Any]:
    if skipped:
        return _result("not_readable", reason=SKIP_REASONS[skipped])
    ok, text = read(["shell", *argv])
    if ok:
        return _value(argv, text, value_type)
    if text == "denied":
        return _result("denied", reason="The phone denied the read.")
    if text in {"timeout", "time_budget_reached"}:
        reason = "The read budget ran out." if text == "time_budget_reached" else "The command timed out."
        return _result("timed_out", reason=reason)
    return _result("unreadable", reason="The phone did not return a readable value.")


def _observation(read: dev_detect.Reader, plan: dict[str, Any], value_type: str) -> dict[str, Any]:
    components = [
        _read_part(read, argv, skipped, value_type)
        for argv, skipped in plan["components"]
    ]
    if len(components) == 1:
        return components[0]
    for component, (argv, _) in zip(components, plan["components"], strict=True):
        component["source"] = " ".join(argv) if argv else None
    for state in ("denied", "timed_out", "unreadable", "not_readable"):
        if failure := next((part for part in components if part["state"] == state), None):
            return {**_result(state, reason=failure["reason"]), "components": components}
    present = [part for part in components if part["state"] == "set"]
    if present:
        hidden = any(part["hidden"] for part in present)
        value = None if hidden else dev_catalog.bound_value([part["value"] for part in present])
        return {**_result("set", value=value, hidden=hidden), "components": components}
    observation = next((part for part in components if part["state"] == "empty"), components[0])
    return {**_result(observation["state"], reason=observation["reason"]), "components": components}


@operation("Reading Developer Options sources")
def explain_device(
    serial: str, *, section: str | None = None, adb_path: Path | str | None = None,
) -> dict[str, Any]:
    serial = dev_options._validate_serial(serial)
    catalog = dev_options._loaded_catalog()
    adb = dev_options._resolve_adb_path(adb_path)
    identity = dev_options._read_identity(adb, serial)

    deadline = time.monotonic() + dev_options.CATALOG_READ_SECONDS
    read = dev_options._reader(adb, serial, deadline=deadline)
    unread: list[dict[str, str]] = []
    transport = dev_options._transport(serial)
    detection = dev_detect.detect_oem(read, unread, transport=transport)
    api, oem = dev_options._known_api(detection["api_level"]), detection["oem"]
    build = dev_detect.detect_build(read, api, unread)
    eligible_profiles = {
        profile.name for profile in dev_profiles.PROFILES
        if dev_profiles.evaluate(profile, api=api, oem=oem, transport=transport)["eligible"]
    }
    metadata = {entry["id"]: entry for entry in catalog["entries"]}
    counts = dict.fromkeys(STATES, 0)
    entries = []
    for item in dev_catalog.plan_reads(api, oem, identity.android_user):
        entry = metadata[item["id"]]
        if section and section.casefold() not in entry["section"].casefold():
            continue
        observation = _observation(read, item, entry["value_type"])
        counts[observation["state"]] += 1
        profiles = [name for name in entry["automated_by"] if name in eligible_profiles]
        change = "profile" if profiles else ("never" if entry["automation"] == "never_automate" else "phone_only")
        entries.append({
            "id": entry["id"], "label": entry["ui_name"], "section": entry["section"], "layer": entry["layer"],
            "change": change, "profiles": profiles, **observation,
        })
    return {
        "schema_version": 1, "status": "reported", "exit_code": 0, "api_level": api,
        "preview": build["preview"], "preview_target_api": build["target_api"] if build["preview"] else None,
        "oem": oem, "android_user": identity.android_user, "entries": entries, "counts": counts, "note": NOTE,
    }


def render_explanation(report: dict[str, Any]) -> str:
    groups: dict[str, list[str]] = {}
    for entry in report["entries"]:
        state = STATES[entry["state"]]
        if entry["hidden"]:
            state += " (hidden)"
        elif entry["value"] is not None:
            state += f" ({entry['value']})"
        elif entry["reason"]:
            state += f" ({entry['reason']})"
        change = {
            "phone_only": "only on the phone", "never": "never",
            "profile": f"profile {', '.join(entry['profiles'])}",
        }[entry["change"]]
        groups.setdefault(entry["section"], []).append(f"  {entry['label']} | {state} | {change}")
    header = f"Developer Options for reported API {report['api_level']}, {report['oem']}, Android user {report['android_user']}"
    if report["preview"]:
        header += " (preview build)"
    lines = [header, report["note"]]
    for section, entries in groups.items():
        lines.extend((section, *entries))
    counts = ", ".join(f"{count} {STATES[state]}" for state, count in report["counts"].items() if count)
    total = len(report["entries"])
    noun = "entry" if total == 1 else "entries"
    lines.append(f"{total} {noun}" + (f" ({counts})" if counts else ""))
    return "\n".join(lines)


@dev_options.dev_options_app.command("explain-device")
def explain_device_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target serial."),
    section: str | None = typer.Option(None, "--section", help="Only sections containing this text, ignoring case."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Read applicable Developer Options sources and show how each option can be changed."""
    try:
        report = explain_device(serial, section=section)
    except dev_options.DevOptionsError as exc:
        dev_options._emit_error(
            exc, json_output=json_output, command="dev-options explain-device",
            report={"schema_version": 1, "status": "refused", "exit_code": 1, "note": NOTE},
        )
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(report, sort_keys=True) if json_output else render_explanation(report))
